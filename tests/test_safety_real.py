"""Garde-fous de table, lots 0 et 1, sur la pile réelle (hub, codex, rules, characters, media) : les limites privées
d'un joueur, fixées dans le VRAI hub, arrivent sans nom au MJ IA ; un scénario du VRAI codex dont un thème heurte sa
ligne déclenche l'avertissement anonyme au lancement (§13). Seul le modèle est factice (réactif)."""
import asyncio

import pytest

from rpg_gm_agents import harness
from rpg_gm_agents.mcp_clients.registry import CallContext
from tests.support.real_stack import UNIVERSE, missing_reason
from tests.test_real_services import real_env, stack  # noqa: F401 - pile partagée du module

pytestmark = pytest.mark.skipif(missing_reason() is not None, reason=missing_reason() or "")


def test_launch_check_and_narrator_limits_against_the_real_hub_and_codex(stack, tmp_path):
    s = stack
    gm_secret = s.hub_cmd(op="table_setup")["gm_secret"]  # gm-agents avec hub:read, comme en production
    assert s.hub_cmd(op="set_limits", items=[
        {"type": "line", "theme": "torture"}, {"type": "veil", "theme": "gore"},
        {"type": "line", "text": "No slavery, not even mentioned"}]) == {"ok": True}
    slug = UNIVERSE.split("/")[1]
    s.api("codex", "POST", f"/api/v1/universes/{slug}/entities", s.user_token("admin", "codex"), json={
        "universe_id": UNIVERSE, "visibility": "gm", "id": "scenario/lighthouse", "type": "scenario",
        "name": {"en": "The dark lighthouse", "fr": None}, "data": {"sensitive_themes": [
            {"theme": "torture", "treatment": "normal"}, {"theme": "slavery", "treatment": "normal"},
            {"theme": "gore", "treatment": "normal"}, {"theme": "confinement", "treatment": "veil"}]}})
    env = real_env(s, tmp_path / "gm.sqlite") | {"GM_AGENTS_HUB_SECRET": gm_secret, "HUB_MCP_URL": s.hub["origin"] + "/mcp"}
    svc, _, _ = harness.real_services({"characters": [{"ref": "characters:character/" + s.seed["character_id"]}],
                                       "turns": []}, env)
    ctx = CallContext(view="gm", session_id="s1", turn_id="t1", campaign_ref=s.hub["campaign_id"],
                      universe_ref="codex:" + UNIVERSE, edition_id="dnd5e-srd-5.2.1", lang="en")
    result = asyncio.run(svc.turns.safety.launch_check(ctx, "scenario/lighthouse"))
    # torture : ligne cochée ; slavery : ligne écrite, jugée par le petit modèle ; gore n'est qu'un voile.
    assert result == {"status": "checked", "warnings": [{"theme": "torture"}, {"theme": "slavery"}], "free_text": "checked"}
    block = asyncio.run(svc.turns.safety.block(ctx, "scenario/lighthouse"))
    assert "Torture" in block and "No slavery" in block and "Gore" in block and "confinement" in block
    assert s.hub["alice"] not in block and "alice" not in block
