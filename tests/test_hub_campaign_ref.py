"""Régression « 404 sur campaign/<uuid> » (xfail de l'e2e rpg-platform PR #2).

Le hub génère des campagnes `campaign/<uuid4>` (rpg_hub.core.campaigns). Le service les accepte déjà : le pont de table lit
`campaign_ref` dans le contexte du hub. Le 404 venait de la garde d'isolation (TableBridge.authorize) face à des fiches du
monde factice figées sur `campaign/demo`. La garde est légitime et reste ; le monde factice suit désormais la campagne.
"""
import time
import uuid

import pytest

from rpg_gm_agents.auth import Principal
from rpg_gm_agents.errors import NotFound
from rpg_gm_agents.table_bridge import TableBridge
from tests.support.env import Env
from tests.support.world import EDITION, World

HUB_CAMPAIGN = "campaign/" + str(uuid.uuid4())
UNIVERSE = "codex:universe/aria"


def test_world_follows_the_requested_campaign():
    world = World(HUB_CAMPAIGN)
    ident = world.characters.add_pc()
    assert world.characters.sheets[ident]["campaign_ref"] == HUB_CAMPAIGN
    assert world.ctx(ident).campaign_ref == HUB_CAMPAIGN
    other = World()
    assert other.characters.sheets[other.characters.add_pc()]["campaign_ref"] == "campaign/demo"  # défaut inchangé


def _authorize(tmp_path, sheet_campaign):
    """Autorisation déléguée par la table (machine) pour un PJ, contexte du hub = campagne `campaign/<uuid>`."""
    subject = "user/" + str(uuid.uuid4())
    table_id = str(uuid.uuid4())
    env = Env(tmp_path, members={(subject, HUB_CAMPAIGN): "gm", ("service/table", HUB_CAMPAIGN): "gm"})
    ref = "characters:character/" + env.pc
    env.world.characters.sheets[env.pc].update(campaign_ref=sheet_campaign, owner_sub=subject, universe_ref=UNIVERSE,
                                               edition_id=EDITION)
    bridge = TableBridge(env.services)

    async def context(_):
        return {"campaign_ref": HUB_CAMPAIGN, "universe_ref": UNIVERSE, "edition_id": EDITION, "gm_type": "ai",
                "session": {"id": "session/" + table_id, "state": "running"},
                "participants": [{"role": "gm", "user_id": subject, "character_ref": ref}]}

    bridge.context = context
    machine = Principal({"sub": "service/table", "token_use": "service", "scope": ["gm-agents:run"],
                         "exp": int(time.time()) + 600, "campaigns": {HUB_CAMPAIGN: "gm"}})
    return env.client.portal.call(lambda: bridge.authorize(machine, table_id, subject, need_gm=True, actor_ref=ref))


def test_hub_uuid_campaign_is_authorized_when_the_character_belongs_to_it(tmp_path):
    authority = _authorize(tmp_path, HUB_CAMPAIGN)
    assert authority.context["campaign_ref"] == HUB_CAMPAIGN and authority.name == "Elarion"


def test_isolation_guard_kept_for_a_character_of_another_campaign(tmp_path):
    with pytest.raises(NotFound):  # c'est le 404 de l'e2e : fiche sur campaign/demo, table sur campaign/<uuid>
        _authorize(tmp_path, "campaign/demo")
