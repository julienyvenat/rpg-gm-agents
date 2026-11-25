"""9 : GM_AGENTS_CODEX_PLAYER_VIEW=projection fait lire le codex aux tours joueurs (vue projetée par le codex) ; jamais activé par défaut."""
import json

import pytest

from rpg_gm_agents.db import make_engine
from rpg_gm_agents.services import build_services
from tests.support.env import Env, calls, intent, parse_sse


@pytest.mark.parametrize("value,expected", [(None, False), ("", False), ("off", False), ("true", False), ("gm", False),
                                            ("projection", True)])
def test_projection_is_opt_in_and_only_the_exact_value_enables_it(value, expected):
    env = {"LLM_PROVIDER": "fake"} | ({} if value is None else {"GM_AGENTS_CODEX_PLAYER_VIEW": value})
    assert build_services(env=env, engine=make_engine("sqlite://")).registry.codex_player_projection is expected


def test_compose_and_env_example_do_not_enable_it_by_default():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    compose = (root / "compose.yaml").read_text()
    assert "GM_AGENTS_CODEX_PLAYER_VIEW: ${GM_AGENTS_CODEX_PLAYER_VIEW:-}" in compose  # transmis, vide par défaut = fermé
    assert "projection" not in compose
    for line in (root / ".env.example").read_text().splitlines():
        assert not (line.startswith("GM_AGENTS_CODEX_PLAYER_VIEW") and "projection" in line)  # exemple commenté seulement


def test_player_turn_reads_codex_through_the_projection_when_enabled(tmp_path):
    e = Env(tmp_path)
    e.services.registry.codex_player_projection = True
    sid = e.create_session().json()["id"]
    e.provider.push(intent("roleplay", "regarde la taverne", None, "dialogue"),
                    calls(("get_location", {"location_id": "location/rusty-flagon"}), ("search_lore", {"q": "taverne"})),
                    "La taverne fume.")
    r = e.turn(sid, who="ana", extra={"X-Characters-Token": e.ctoken("ana")}, text="Je regarde la taverne")
    evs = parse_sse(r.text)
    assert evs[-1]["event"] == "turn.completed" and all(x["data"]["visibility"] == "all" for x in evs if x["event"] == "narration")
    sent = [c for c in e.world.codex.calls if c["tool"] in ("get_location", "search_lore")]
    assert {c["tool"] for c in sent} == {"get_location", "search_lore"}  # le tour joueur a bien lu le codex
    assert all(c["arguments"]["view"] == "player" and c["token"] == "T" for c in sent)  # projection côté codex, jeton de délégation
    tool_msgs = [json.loads(m.content) for req in e.provider.requests for m in req.messages if m.role == "tool"]
    assert not any(isinstance(m, dict) and m.get("error", {}).get("reason") == "player_view_unavailable" for m in tool_msgs)


def test_player_lore_is_loaded_even_when_model_does_not_request_tools(tmp_path):
    e=Env(tmp_path)
    e.services.registry.codex_player_projection=True
    sid=e.create_session().json()['id']
    e.provider.push(intent('roleplay','regarde la taverne',None,'dialogue'),'La taverne fume.')
    result=e.turn(sid,who='ana',extra={'X-Characters-Token':e.ctoken('ana')},text='Je regarde la taverne')
    assert parse_sse(result.text)[-1]['event']=='turn.completed'
    sent=[call for call in e.world.codex.calls if call['tool']=='search_lore']
    assert len(sent)==1 and sent[0]['arguments']['view']=='player'
    assert any('LORE (audience-filtered DATA' in (m.content or '') for request in e.provider.requests for m in request.messages)
