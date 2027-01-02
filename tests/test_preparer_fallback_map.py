"""CDC « Décors et cartes de combat en 3D », lot 3 (DC-16) : une scène à rencontre dont le lieu n'est sur aucune carte
reçoit une carte 2D de secours, écrite par la préparation avec l'image de combat de la rencontre (codex et media simulés)."""
from dataclasses import replace

from rpg_gm_agents.mcp_clients.backend import ToolResult

from .test_preparer import U, FakeCodex, entity
from .test_preparer_media import FakeMedia, run, scene, services


class MapCodex(FakeCodex):
    def __init__(self, *, encounter=True, on_map=None, skipped=None):
        super().__init__()
        self.calls, self.on_map, self.skipped = [], on_map, skipped
        if encounter:
            self.entities["encounter/ambush"] = entity("encounter/ambush", "Embuscade", "Des pillards sous le quai.",
                                                       scene_id="scene/dock", position=0,
                                                       creatures=[{"rules_ref": {"ref": "rules:monster/bandit"}, "count": 3}])

    def material(self, owner_id):
        result = super().material(owner_id)
        if owner_id != U:
            result["location_map"] = self.on_map
        return result

    def handle(self, tool, args, token):
        if tool == "store_fallback_map":
            self.calls.append(args)
            if self.skipped:
                return {"status": "skipped", "reason": self.skipped}
            return {"status": "stored", "map": {"id": "map/dock"}}
        return super().handle(tool, args, token)


def play(codex):
    media = FakeMedia()
    svc, tokens = services(codex, media)
    run(svc, owners=[(U, "scene/dock")])
    media.finish()
    run(svc, owners=[(U, "scene/dock")])
    return svc, media, tokens


def test_a_scene_with_an_encounter_and_no_map_gets_a_fallback_map_from_the_battlemap_image():
    codex = MapCodex()
    play(codex)
    battlemap = scene(codex)[("image", "encounter/ambush")]
    assert len(codex.calls) == 1
    assert codex.calls[0] == {"universe_id": U, "location_id": "location/dock", "map": {"asset_ref": battlemap["media"]["assets"][0]}}


def test_no_call_while_the_image_is_not_ready():
    codex = MapCodex()
    media = FakeMedia()
    svc, _ = services(codex, media)
    run(svc, owners=[(U, "scene/dock")])
    assert codex.calls == []


def test_a_location_already_on_a_map_gets_no_call():
    codex = MapCodex(on_map="map/coast")
    play(codex)
    assert codex.calls == []


def test_a_scene_without_encounter_gets_no_call():
    codex = MapCodex(encounter=False)
    play(codex)
    assert codex.calls == []


def test_a_skipped_answer_is_not_an_error():
    codex = MapCodex(skipped="map_exists")
    play(codex)
    assert len(codex.calls) == 1 and "scene/dock" not in codex.pending()


def test_a_refused_call_does_not_block_the_scene():
    class Refusing(MapCodex):
        def handle(self, tool, args, token):
            if tool == "store_fallback_map":
                self.calls.append(args)
                return ToolResult(False, {"error": {"code": "service_unavailable"}}, "service_unavailable")
            return super().handle(tool, args, token)
    codex = Refusing()
    play(codex)
    assert len(codex.calls) == 1 and "scene/dock" not in codex.pending()


def test_an_image_of_an_encounter_removed_from_the_scene_is_not_used():
    class Stale(MapCodex):
        def material(self, owner_id):
            result = super().material(owner_id)
            if owner_id != U:  # image prête d'une rencontre retirée de la scène ; celle de la rencontre présente n'est pas prête
                result["elements"] = [*result["elements"], {"kind": "image", "key": "encounter/removed", "status": "ready",
                                                            "media": {"assets": ["media:asset/removed"]}}]
            return result
    codex = Stale()
    svc, _ = services(codex, FakeMedia())
    run(svc, owners=[(U, "scene/dock")])
    assert codex.calls == []


def test_without_preparation_media_no_fallback_map_is_requested():
    codex = MapCodex()
    media = FakeMedia()
    svc, _ = services(codex, media)
    run(svc, owners=[(U, "scene/dock")])
    media.finish()
    svc.settings = replace(svc.settings, preparer_media=False)
    run(svc, owners=[(U, "scene/dock")])
    assert codex.calls == []
