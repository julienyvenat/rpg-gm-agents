"""Independent deterministic probes: cleanup under recancellation and durable caps."""
import asyncio
from types import SimpleNamespace

import pytest
from sqlmodel import Session, select

from rpg_gm_agents.config import Limits
from rpg_gm_agents.db import GameSession
from rpg_gm_agents.harness import play_script
from rpg_gm_agents.mcp_clients.backend import HttpMcpBackend, ToolResult
from tests.support.env import Env


def test_second_cancellation_cannot_interrupt_mcp_cleanup(monkeypatch):
    async def probe():
        entered=asyncio.Event();cleaning=asyncio.Event();release=asyncio.Event();finished=asyncio.Event()
        backend=HttpMcpBackend('https://unused.invalid/mcp');children=[]
        async def inner(*args,**kwargs):
            children.append(asyncio.current_task());entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cleaning.set()
                await release.wait()
                finished.set()
                # SDKs can swallow cancellation: caller must still see CancelledError.
                return ToolResult(True,{'cleaned':True})
        monkeypatch.setattr(backend,'_call',inner)
        outer=asyncio.create_task(backend.call('get_character',{},token=None,request_id='cleanup-probe'))
        try:
            await asyncio.wait_for(entered.wait(),2)
            outer.cancel();await asyncio.wait_for(cleaning.wait(),2)
            outer.cancel()
            # Give outer and propagated cancellation several scheduling opportunities.
            for _ in range(5):await asyncio.sleep(0)
            assert not children[0].done(), 'second cancellation aborted SDK cleanup'
            assert not outer.done(), 'call returned while cleanup remained unfinished'
            release.set()
            with pytest.raises(asyncio.CancelledError):await asyncio.wait_for(outer,2)
            assert finished.is_set() and children[0].done()
        finally:
            release.set()
            if not outer.done():outer.cancel()
            await asyncio.gather(outer,*children,return_exceptions=True)
        assert all(task.done() for task in children)
    asyncio.run(probe())


def test_direct_game_session_defaults_match_default_service_limits():
    limits=Limits()
    session=GameSession(campaign_ref='campaign/test',universe_ref='codex:universe/test',edition_id='test',owner_sub='user/test')
    assert session.budget_tokens==limits.max_tokens_per_session
    assert session.budget_eur==limits.max_eur_per_session


@pytest.mark.parametrize('tokens,eur',[(11_111,0.23),(1_500_000,1.0),(2_000_000,2.0)])
def test_harness_durable_caps_match_real_api_configuration(tmp_path,monkeypatch,tokens,eur):
    limits=Limits(max_tokens_per_session=tokens,max_eur_per_session=eur)
    env=Env(tmp_path,limits=limits)
    try:
        response=env.create_session(budget_tokens=10**9,budget_eur=10**6)
        assert response.status_code==201,response.text
        api=response.json();assert (api['budget_tokens'],api['budget_eur'])==(tokens,eur)
        async def start(request,view):
            async def events():
                yield SimpleNamespace(seq=1,event='turn.completed',visibility='all',data={})
            return events()
        async def drain():pass
        monkeypatch.setattr(env.services.turns,'start',start);monkeypatch.setattr(env.services.turns,'drain',drain)
        asyncio.run(play_script({'turns':[{'text':'No actual provider call'}]},env.services,[env.pc],['Elarion']))
        with Session(env.services.engine) as db:
            row=db.exec(select(GameSession).where(GameSession.owner_sub=='user/harness')).one()
            assert (row.budget_tokens,row.budget_eur)==(api['budget_tokens'],api['budget_eur'])
            assert row.spent_tokens==0 and row.spent_eur==0
        assert env.provider.requests==[]
    finally:
        env.client.__exit__(None,None,None)
