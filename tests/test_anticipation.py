"""Préparation anticipée pendant la partie (CDC « Accès rapide aux tables », lot 5 : ART-14, ART-15, ART-17, ART-18).

Le faux codex suit le contrat de `get_upcoming` (rpg-codex, docs/preparation.md) et le faux rpg-media celui de la
priorité `anticipated` et de `cancel_job` (rpg-media, docs/jobs.md).
"""
import asyncio
import json
from dataclasses import replace

from rpg_gm_agents.agents.prepared_media import request_for
from rpg_gm_agents.agents.preparer import battlemap_prompt, plan
from rpg_gm_agents.anticipation import Anticipation, needs
from rpg_gm_agents.config import Settings
from rpg_gm_agents.mcp_clients.registry import CallContext

from .test_preparer import U, FakeCodex, entity
from .test_preparer_media import FakeMedia, services


class Crypt(FakeCodex):
    """scene/dock → scene/door (rencontre de goules, secrète) → scene/ambush ; scene/dock → scene/lighthouse (autre chemin)."""

    def __init__(self):
        super().__init__()
        self.entities["scene/dock"]["data"]["issues"] = [
            {"id": "crypt", "text": {"fr": "Descendre"}, "next_scene_id": "scene/door"},
            {"id": "light", "text": {"fr": "Monter"}, "next_scene_id": "scene/lighthouse"}]
        self.entities["location/crypt"] = entity("location/crypt", "Crypte", "Caveaux humides sous le phare.",
                                                 terrain="dalles brisées, sarcophages")
        self.entities["scene/door"] = entity("scene/door", "La porte", "Une porte de fer rouillée.", act_id="act/arrival",
                                             location_id="location/crypt", npc_ids=[],
                                             issues=[{"id": "open", "text": {"fr": "Ouvrir"}, "next_scene_id": "scene/ambush"}])
        self.entities["scene/lighthouse"] = entity("scene/lighthouse", "Le phare", "L'escalier en colimaçon.",
                                                   act_id="act/arrival", location_id="location/dock", npc_ids=[])
        self.entities["scene/ambush"] = entity("scene/ambush", "L'embuscade", "Les goules attendent.", act_id="act/arrival",
                                               location_id="location/crypt", npc_ids=[])
        self.entities["encounter/ghouls"] = entity("encounter/ghouls", "Goules", "Trois goules affamées.",
                                                   scene_id="scene/door", context="Elles jaillissent des sarcophages.",
                                                   creatures=[{"rules_ref": {"ref": "rules:monster/ghoul"}, "count": 3}])
        self.upcoming_calls = []

    def upcoming(self, scene_id, depth):
        horizon, frontier = [(scene_id, 0)], [scene_id]
        for distance in range(1, depth + 1):
            frontier = [i["next_scene_id"] for s in frontier for i in self.entities[s]["data"].get("issues") or []
                        if i.get("next_scene_id") in self.entities]
            horizon += [(s, distance) for s in frontier]
        scenes = []
        for owner, distance in horizon:
            elements = [e for (o, _, _), e in self.elements.items() if o == owner]
            encounters = [e for e in self.entities.values() if e["type"] == "encounter" and e["data"]["scene_id"] == owner]
            scenes.append({"id": owner, "distance": distance, "secret": True,
                           "prepared": [{"kind": e["kind"], "key": e["key"], "status": e["status"],
                                         "ready": e["status"] == "ready" and (e["kind"] in ("waiting_text", "loot")
                                                                              or bool((e.get("media") or {}).get("assets")))}
                                        for e in elements],
                           "npcs": [], "encounters": [{"id": e["id"], "secret": True, "creatures": [],
                                                       "battlemap": next((x["key"] for x in elements if x["kind"] == "image"
                                                                          and x["key"] == e["id"]), None)}
                                                      for e in encounters]})
        return {"universe_id": U, "campaign_ref": "campaign/a", "scene_id": scene_id, "depth": depth, "scenes": scenes}

    def handle(self, tool, args, token):
        if tool == "get_upcoming":
            assert args["universe_id"] == U and args["campaign_ref"] in ("campaign/a", "campaign/a2")
            self.upcoming_calls.append(args["scene_id"])
            return self.upcoming(args["scene_id"], args["depth"])
        return super().handle(tool, args, token)


class PriorityMedia(FakeMedia):
    """Contrat de rpg-media : la priorité est hors de l'empreinte ; une demande anticipée remonte un job identique en file."""

    def __init__(self):
        super().__init__()
        self.cancelled, self.priority, self.keys = [], {}, {}

    def handle(self, tool, args, token):
        if tool.startswith("generate_"):
            key = json.dumps([tool, {k: v for k, v in args["body"].items() if k != "priority"}], sort_keys=True)
            known = self.keys.get(key)
            if known is not None and self.jobs[known]["status"] in ("queued", "done"):
                if args["body"].get("priority") == "anticipated" and self.jobs[known]["status"] == "queued":
                    self.priority[known] = "anticipated"
                self.submitted.append((tool, args["body"], token))
                return {k: v for k, v in self.jobs[known].items() if k != "kind"}
            job = self._submit(tool, args, token)
            self.keys[key] = job["id"]
            self.priority[job["id"]] = args["body"].get("priority", "normal")
            return job
        if tool == "cancel_job":
            job = self.jobs["job/" + args["ident"]]
            if job["status"] == "queued":
                job.update(status="failed", error_code="cancelled")
                self.cancelled.append(job["id"])
            return {k: v for k, v in job.items() if k != "kind"}
        return super().handle(tool, args, token)

    def _submit(self, tool, args, token):
        image = args["body"].get("image") or {}
        if image.get("type") == "battlemap":  # le faux media ne sait faire que des images de scène
            args = {**args, "body": {**args["body"], "image": {**image, "type": "scene"}}}
        return super().handle(tool, args, token)


class Scenes:
    def __init__(self, current):
        self.current = current

    async def overview(self, session_id, lang="fr"):
        return {"scenario_id": "scenario/light", "current": {"scene_id": self.current}}


def ctx():
    return CallContext(view="player", session_id="s1", turn_id="t1", campaign_ref="campaign/a",
                       universe_ref="codex:" + U, lang="fr")


def anticipation(codex, media, current="scene/dock"):
    svc, _ = services(codex, media)
    return Anticipation(svc, Scenes(current))


def test_the_combat_map_of_an_encounter_is_prepared_by_code_with_a_square_grid():
    codex = Crypt()
    material = codex.material("scene/door")
    parts = {part.name: part for part in plan(material, "fr")}
    part = parts["battlemap:encounter/ghouls"]
    assert part.kind == "image" and part.keys == [("encounter/ghouls", 1, None)]
    prompt = battlemap_prompt(material, "encounter/ghouls")
    assert "Crypte" in prompt and "sarcophages" in prompt
    tool, body = request_for({"kind": "image", "key": "encounter/ghouls", "data": {"prompt": prompt, "prompt_lang": "fr"}},
                             "codex:" + U, "fr", Settings(provider="fake", env="dev"))
    assert tool == "prepare_image" and "subject_ref" not in body  # carte de combat : pas une image de la scène
    assert body["image"] == {"type": "battlemap", "prompt": prompt, "width": 1024, "height": 1024, "lang": "fr",
                             "grid": {"columns": 16, "rows": 16, "cell_size_px": 64}}


def test_a_planned_encounter_is_ready_before_the_group_reaches_it():
    """§13 : « une rencontre prévue est prête avant que le groupe l'atteigne » ; priorité de la file respectée."""
    codex, media = Crypt(), PriorityMedia()
    service = anticipation(codex, media)
    report = asyncio.run(service.run(ctx(), "scene/dock"))
    assert report["horizon"] == ["scene/dock", "scene/door", "scene/lighthouse"]
    assert set(report["prepared"]) == {"scene/dock", "scene/door", "scene/lighthouse"}
    assert media.submitted and all(body["priority"] == "anticipated" for _, body, _ in media.submitted)
    battlemap = [body for tool, body, _ in media.submitted if body.get("image", {}).get("grid")]
    assert len(battlemap) == 1 and "Crypte" in battlemap[0]["image"]["prompt"]
    media.finish()
    again = asyncio.run(service.run(ctx(), "scene/dock"))  # tour suivant : les médias sont rattachés
    door = codex.upcoming("scene/door", 0)["scenes"][0]
    assert not needs(door), door  # la porte n'est pas encore atteinte, et tout y est prêt (carte de combat comprise)
    assert door["encounters"][0]["battlemap"] == "encounter/ghouls"
    assert again["outcome"] == "prepared"
    third = asyncio.run(service.run(ctx(), "scene/dock"))
    assert third["outcome"] == "ready" and third["prepared"] == []  # plus rien à faire : ni modèle ni media


def test_what_becomes_improbable_is_cancelled_and_what_is_done_stays():
    codex, media = Crypt(), PriorityMedia()
    service = anticipation(codex, media)
    asyncio.run(service.run(ctx(), "scene/dock"))
    queued = {job["id"] for job in media.jobs.values() if job["status"] == "queued"}
    jobs = lambda *owners: {e["media"]["job"] for (o, _, _), e in codex.elements.items()
                            if o in owners and (e.get("media") or {}).get("job")}
    lighthouse = jobs("scene/dock", "scene/lighthouse")  # le quai quitté et le chemin du phare
    assert jobs("scene/lighthouse") and lighthouse <= queued
    # Le groupe descend dans la crypte : le quai et le phare ne sont plus le court terme probable.
    report = asyncio.run(service.run(ctx(), "scene/door"))
    assert report["horizon"] == ["scene/ambush", "scene/door"]
    assert set(report["cancelled"]) == lighthouse == set(media.cancelled)
    assert all(media.jobs[j]["status"] == "queued" for j in queued - lighthouse)  # la crypte continue
    # Le texte préparé du phare reste dans l'univers pour une séance suivante (ART-18).
    assert codex.scene_elements("scene/lighthouse")[("narration", "main")]["text"]["fr"]


def test_nothing_is_sent_to_the_table_or_the_players():
    """ART-17 : aucune écriture vers la table ; des jobs de préparation, sans campagne, illisibles par les joueurs."""
    codex, media = Crypt(), PriorityMedia()
    service = anticipation(codex, media)
    asyncio.run(service.run(ctx(), "scene/dock"))
    assert all("campaign_ref" not in body for _, body, _ in media.submitted)  # vérifié aussi par FakeMedia
    assert set(service.s.registry._backends) == {"codex", "media"}  # aucune table branchée : rien ne peut y partir


def test_after_a_turn_the_current_scene_is_read_and_prepared_in_the_background():
    codex, media = Crypt(), PriorityMedia()
    service = anticipation(codex, media, current="scene/door")

    async def turn():
        service.after_turn("s1", ctx())
        service.after_turn("s1", ctx())  # même campagne déjà en cours : pas de second passage
        await service.drain()

    asyncio.run(turn())
    assert codex.upcoming_calls == ["scene/door"]
    assert ("scene/ambush", "image", "main") in codex.elements


def test_without_preparation_media_nothing_runs():
    codex, media = Crypt(), PriorityMedia()
    svc, _ = services(codex, media)
    svc.settings = replace(svc.settings, preparer_media=False)
    service = Anticipation(svc, Scenes("scene/dock"))
    service.after_turn("s1", ctx())
    assert not service._tasks and codex.upcoming_calls == []


def test_a_queued_ordinary_job_is_raised_when_its_scene_comes_near():
    """Revue : la préparation d'avant séance a déjà mis la porte en file, en priorité ordinaire ; la porte devient proche."""
    from rpg_gm_agents.preparation_service import PreparationService
    codex, media = Crypt(), PriorityMedia()
    service = anticipation(codex, media)
    asyncio.run(PreparationService(service.s).run(owners=[(U, "scene/door")]))
    door = {e["media"]["job"] for (o, _, _), e in codex.elements.items() if o == "scene/door" and (e.get("media") or {}).get("job")}
    assert door and all(media.priority[job] == "normal" for job in door)
    asyncio.run(service.run(ctx(), "scene/dock"))
    assert all(media.priority[job] == "anticipated" for job in door)  # même job, remonté devant la file


def test_improvised_corrected_or_failed_elements_do_not_restart_the_preparation():
    scene = {"prepared": [{"kind": "npc_line", "ready": False, "status": "ready", "improvised": True},
                          {"kind": "narration", "ready": False, "status": "ready", "corrected": True},
                          {"kind": "image", "ready": False, "status": "error"},
                          {"kind": "music", "ready": True, "status": "ready"}],
             "encounters": [{"id": "encounter/x", "battlemap": "prepared/x"}]}
    assert not needs(scene)
    scene["prepared"].append({"kind": "image", "ready": False, "status": "in_progress"})
    assert needs(scene)


def test_a_campaign_never_cancels_what_another_campaign_on_the_same_universe_still_needs():
    codex, media = Crypt(), PriorityMedia()
    service = anticipation(codex, media)
    other = CallContext(view="player", session_id="s2", turn_id="t2", campaign_ref="campaign/a2",
                        universe_ref="codex:" + U, lang="fr")
    asyncio.run(service.run(ctx(), "scene/dock"))
    asyncio.run(service.run(other, "scene/lighthouse"))  # l'autre table est au phare
    report = asyncio.run(service.run(ctx(), "scene/door"))
    lighthouse = {e["media"]["job"] for (o, _, _), e in codex.elements.items()
                  if o == "scene/lighthouse" and (e.get("media") or {}).get("job")}
    assert lighthouse and not lighthouse & set(report["cancelled"])
    assert report["cancelled"]  # le quai, quitté par les deux tables, est bien annulé
