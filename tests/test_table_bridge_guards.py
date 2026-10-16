"""Authorization boundaries with deterministic downstream timing doubles."""
import asyncio
from uuid import uuid4

import pytest

from rpg_gm_agents.agents.effects import apply_effects
from rpg_gm_agents.agents.models import Effect
from rpg_gm_agents.config import Settings,Limits
from rpg_gm_agents.errors import Unauthorized
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.llm.types import Message
from rpg_gm_agents.mcp_clients.backend import CallableBackend
from rpg_gm_agents.mcp_clients.registry import ToolRegistry,CallContext,ENGINE
from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider


def test_llm_response_after_expiry_is_charged_but_not_returned():
    active=[True]
    async def authority():
        if not active[0]: raise Unauthorized('Expired')
    def response(_):
        active[0]=False
        return 'GM_SECRET_FROM_PROVIDER'
    provider=FakeProvider([response])
    client=LLMClient(provider,Settings())
    budget=SessionBudget(Limits()).open_turn()
    budget.authorize=authority
    with pytest.raises(Unauthorized):
        asyncio.run(client.complete('narrator',[Message('user','Describe')],budget))
    assert len(provider.requests)==1 and budget.tokens>0


def test_read_tool_cannot_return_secret_after_authority_changes():
    active=[True]
    async def authority():
        if not active[0]: raise Unauthorized('Expired')
    def read(*_):
        active[0]=False
        return {'secret':'GM_SECRET_FROM_TOOL'}
    backend=CallableBackend(read)
    registry=ToolRegistry({'characters':backend},StaticTokenProvider({'rpg-characters':'unit-token'}))
    actor=str(uuid4())
    ctx=CallContext(view='gm',character_ids=frozenset([actor]),authorize=authority)
    with pytest.raises(Unauthorized):
        asyncio.run(registry.call(ENGINE,'get_character',{'ident':actor},ctx))
    assert len(backend.calls)==1


def test_committed_effect_receipt_survives_expiry_and_next_effect_stops():
    active=[True]
    writes=[]
    async def authority():
        if not active[0]: raise Unauthorized('Expired')
    def backend(tool,args,_):
        if tool=='get_character': return {'version':1,'state':{'hp_current':10}}
        assert tool=='apply_damage'
        writes.append(args['operation_id'])
        active[0]=False
        return {'version':2,'state':{'hp_current':7}}
    registry=ToolRegistry({'characters':CallableBackend(backend)},StaticTokenProvider({'rpg-characters':'unit-token'}))
    actor=str(uuid4())
    ctx=CallContext(view='gm',turn_id=str(uuid4()),character_ids=frozenset([actor]),authorize=authority)
    effects=[Effect(label,'damage','pc',actor,{'amount':3},[],True) for label in ('first','second')]
    received=[]
    with pytest.raises(Unauthorized):
        asyncio.run(apply_effects(effects,registry,ctx,mode='ai_gm',authorize=authority,on_event=received.append))
    assert len(writes)==1 and len(received)==1
    assert received[0].event=='effect.applied' and received[0].data['receipt']['hp_current']==7
