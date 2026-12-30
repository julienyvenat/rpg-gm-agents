"""Direction artistique proposée par l'architecte et planche de référence (CDC « Direction artistique par univers »,
lot 2 : DAU-3, DAU-9 à DAU-11).

Le faux codex ajoute à celui de l'identité des PNJ la tâche `art_direction` (cible : l'univers), sa fiche et
`propose_art_direction` (refusée si le créateur a modifié la fiche) ; le faux media, la musique (PC de calcul local
seulement) et la révision de fiche appliquée à chaque asset (docs/art-direction.md du codex, image-providers.md de media).
"""
import json

from rpg_gm_agents.agents.art_direction import ArtDirectionDesign, BoardDesign, to_codex
from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.db import make_engine
from rpg_gm_agents.identity_service import IdentityService
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.reactive import ReactiveFakeProvider
from rpg_gm_agents.mcp_clients.backend import ToolResult
from rpg_gm_agents.services import build_services
from tests.test_npc_identity import U, FakeCodex, FakeMedia, Tokens, run

NOTES = "La crypte est sous le phare."
EMPTY = {"images": {"style": None, "references": [], "palette": [], "avoid": None}, "sound": {"music": None, "effects": None},
         "voice": {"tone": None}, "interface": {"accent": None, "title_font": None}}


class ArtCodex(FakeCodex):
    def __init__(self):
        super().__init__()
        self.sheet = {"status": "none", "revision": None, "updated_at": None, **json.loads(json.dumps(EMPTY))}
        self.gm_notes = {"fr": NOTES}
        self.lore = [{"id": "npc/keeper", "type": "npc", "name": {"fr": "Gwen la gardienne"}, "body": {"fr": "Veille sur le phare."}},
                     {"id": "location/lighthouse", "type": "location", "name": {"fr": "Le phare"}, "body": {"fr": "Une tour noire."}},
                     {"id": "item/lantern", "type": "item", "name": {"fr": "La lanterne"}, "body": {"fr": "Laiton terni."}}]

    def modify(self, **parts):
        """Le créateur modifie la fiche dans le Studio : une partie montrée par la planche la remet en file."""
        self.clock += 1
        self.sheet.update(parts, status="modified", revision=(self.sheet["revision"] or 0) + 1, updated_at=f"{self.clock:04d}")
        self.request("art_direction", U, "modified")

    def handle(self, tool, args, token):
        if tool == "get_task_material" and args["kind"] == "art_direction":
            self.calls.append((tool, args))
            return {"universe": {"id": U, "name": {"fr": "La Côte"}, "description": {"fr": "Une côte battue par les vents."}},
                    "task": {**self.tasks[("art_direction", U)], "requested_at": f"{self.tasks[('art_direction', U)]['at']:04d}"},
                    "target": None, "lore": self.lore,
                    "art_direction": json.loads(json.dumps(self.sheet))}  # jamais les notes du MJ
        if tool == "propose_art_direction":
            self.calls.append((tool, args))
            if self.sheet["status"] == "modified" or args.get("expected_revision") != self.sheet["revision"]:
                return ToolResult(False, {"error": {"code": "conflict"}}, "conflict")
            assert "gm_notes" not in args
            self.clock += 1
            self.sheet.update({k: args[k] for k in ("images", "sound", "voice", "interface")}, status="proposed",
                              revision=(self.sheet["revision"] or 0) + 1, updated_at=f"{self.clock:04d}")
            return {"universe_id": U, **self.sheet, "gm_notes": self.gm_notes}
        return super().handle(tool, args, token)


class ArtMedia(FakeMedia):
    def __init__(self, codex):
        super().__init__()
        self.codex = codex
        self.seen = {}

    def handle(self, tool, args, token):
        if tool.startswith("generate_"):  # même demande et même fiche : même job (empreinte de media)
            key = json.dumps([tool, args["body"], self.codex.sheet["revision"]], sort_keys=True)
            if key in self.seen and self.jobs[self.seen[key]]["status"] != "failed":
                return {k: v for k, v in self.jobs[self.seen[key]].items() if k not in ("kind", "applied")}
        if tool == "generate_music" and not self.gpu:
            return ToolResult(False, {"error": {"code": "provider_unavailable"}}, "provider_unavailable")
        result = super().handle(tool, args, token)
        if tool.startswith("generate_"):
            # media applique la fiche lue à ce moment-là (lot 1) et en garde la révision sur l'asset
            self.jobs[result["id"]]["applied"] = self.codex.sheet["revision"]
            self.seen[key] = result["id"]
        return result

    def finish(self):
        pending = [job for job in self.jobs.values() if job["status"] == "queued"]
        super().finish()
        for job in pending:
            if job["kind"] == "music":  # deux versions
                extra = f"asset/{len(self.assets):08d}-0000-4000-8000-000000000000"
                self.assets[extra] = {"id": extra, "provenance": {}}
                job["asset_ids"].append(extra)
            for ident in job["asset_ids"]:
                applied = job.get("applied")
                self.assets[ident]["art_direction"] = {"revision": applied, "source": "universe"} if applied else None

    def bodies(self, tool):
        return [body for name, body in self.submitted if name == tool]


def art_setup(**settings):
    codex, provider = ArtCodex(), ReactiveFakeProvider()
    media = ArtMedia(codex)
    cfg = Settings(provider="fake", env="dev", limits=Limits(), **settings)
    svc = build_services(settings=cfg, llm=LLMClient(provider, cfg), backends={"codex": codex.backend, "media": media.backend},
                         tokens=Tokens(), engine=make_engine("sqlite://"))
    return codex, media, provider, IdentityService(svc)


def settle(service, media, passes=3):
    for _ in range(passes):
        run(service)
        media.finish()
    return run(service)


def test_a_new_universe_gets_a_proposed_sheet_and_a_reference_board():
    """DAU-3 et DAU-9 : fiche proposée à partir du lore, puis un PNJ, un lieu, un objet et un extrait de musique, générés
    par media pour l'univers ; le style n'est jamais dans les prompts (media applique la fiche)."""
    codex, media, provider, service = art_setup()
    codex.request("art_direction", U)
    first = run(service)
    assert first["counts"] == {"in_progress": 1}
    assert codex.sheet["status"] == "proposed" and codex.sheet["revision"] == 1
    assert codex.sheet["images"]["style"] == {"fr": "Gravure à l'encre, brume et lumière rasante",
                                              "en": "Ink engraving, mist and low light"}
    assert codex.sheet["interface"] == {"accent": "#d6b46a", "title_font": "Cinzel"}
    images = media.bodies("generate_image")
    assert [(b["image"]["type"], b["image"]["width"], b["image"]["height"]) for b in images] == [
        ("portrait", 1024, 1024), ("scene", 1536, 1024), ("item", 1024, 1024)]
    assert all(b["universe_ref"] == "codex:" + U and "campaign_ref" not in b for b in images)
    assert "Gwen la gardienne" in images[0]["image"]["prompt"] and "Le phare" in images[1]["image"]["prompt"]
    assert "La lanterne" in images[2]["image"]["prompt"]
    assert not any("Ink engraving" in b["image"]["prompt"] or "#d6b46a" in b["image"]["prompt"] for b in images)
    (music,) = media.bodies("generate_music")
    assert music["music"]["style"] == "Strings and organ" and music["music"]["versions"] == 2
    media.finish()
    assert run(service)["counts"] == {"generated": 1} and codex.pending() == []
    result = codex.tasks[("art_direction", U)]["result"]
    assert (result["sheet_revision"], result["applied_revision"]) == (1, 1)
    assert {key for key in result if key not in ("sheet_revision", "applied_revision")} == {"npc", "place", "item", "music"}
    assert result["npc"]["asset"].startswith("media:asset/") and "Gwen" in result["npc"]["subject"]
    assert len(result["music"]["assets"]) == 2
    assert [r.response_schema["title"] for r in provider.requests] == ["ArtDirectionDesign"]


def test_gm_notes_never_reach_the_model_nor_media():
    codex, media, provider, service = art_setup()
    codex.request("art_direction", U)
    settle(service, media)
    seen = json.dumps([r.messages[-1].content for r in provider.requests] + [body for _, body in media.submitted]
                      + [args for _, args in codex.calls if _ == "propose_art_direction"], ensure_ascii=False)
    assert NOTES not in seen and "crypte" not in seen


def test_a_sheet_modified_by_the_creator_is_never_replaced_only_the_board_is_redone():
    """DAU-11 : une modification importante remet la planche en file ; la fiche du créateur reste la sienne."""
    codex, media, provider, service = art_setup()
    codex.request("art_direction", U)
    settle(service, media)
    neon = {"style": {"en": "Neon cyberpunk"}, "references": [], "palette": ["#00ffee"], "avoid": None}
    codex.modify(images=neon, sound={"music": {"fr": "Synthés froids"}, "effects": None})
    before = len(media.submitted)
    assert settle(service, media)["counts"] == {}
    assert codex.sheet["status"] == "modified" and codex.sheet["images"] == neon
    assert not any(tool == "propose_art_direction" for tool, _ in codex.calls[-12:])
    assert [r.response_schema["title"] for r in provider.requests] == ["ArtDirectionDesign", "BoardDesign"]
    assert len(media.submitted) == before + 4
    assert media.bodies("generate_music")[-1]["music"]["style"] == "Synthés froids"
    result = codex.tasks[("art_direction", U)]["result"]
    assert (result["sheet_revision"], result["applied_revision"]) == (2, 2)


def test_a_creator_edit_during_the_proposal_keeps_the_creators_sheet():
    codex, media, provider, service = art_setup()
    codex.request("art_direction", U)
    original = codex.handle

    def racing(tool, args, token):  # le créateur enregistre sa fiche juste avant la proposition
        if tool == "propose_art_direction" and codex.sheet["status"] != "modified":
            codex.modify(voice={"tone": {"fr": "Joyeux"}})
        return original(tool, args, token)
    codex.backend.handler = racing
    first = run(service)
    assert first["counts"] == {"in_progress": 1} and codex.sheet["voice"] == {"tone": {"fr": "Joyeux"}}
    assert codex.sheet["status"] == "modified"


def test_a_restarted_architect_does_not_propose_again_and_finishes_the_board():
    """Un passage par processus (`identities` sans `--watch`, redémarrage) : le travail en mémoire est perdu. La fiche
    déjà proposée pour cette demande n'est pas reproposée (sinon sa révision change, media refait les images et la
    planche ne finit jamais) ; « Lancer » la repropose."""
    codex, media, provider, service = art_setup()
    codex.request("art_direction", U)
    run(service)
    service.work.clear()  # nouveau processus
    run(service)
    media.finish()
    service.work.clear()
    assert run(service)["counts"] == {"generated": 1} and codex.sheet["revision"] == 1
    assert [r.response_schema["title"] for r in provider.requests] == ["ArtDirectionDesign", "BoardDesign", "BoardDesign"]
    codex.request("art_direction", U, "launch")
    run(service)
    assert codex.sheet["revision"] == 2 and provider.requests[-1].response_schema["title"] == "ArtDirectionDesign"


def test_without_the_local_pc_the_board_is_ready_without_music():
    """DAU-10 : jamais bloquante ; la musique n'existe qu'en local, les images ont leur repli."""
    codex, media, provider, service = art_setup()
    media.gpu = False
    codex.request("art_direction", U)
    assert settle(service, media)["counts"] == {} and codex.pending() == []
    task = codex.tasks[("art_direction", U)]
    assert task["status"] == "ready" and "music" not in task["result"]
    assert {"npc", "place", "item"} <= set(task["result"])


def test_a_board_without_any_image_is_an_error():
    codex, media, provider, service = art_setup()
    codex.request("art_direction", U)
    run(service)
    for job in media.jobs.values():
        job.update(status="failed", error_code="content_rejected")
    assert run(service)["counts"] == {"failed": 1}
    assert codex.tasks[("art_direction", U)]["error_code"] == "content_rejected"


def test_invalid_colours_and_fonts_from_the_model_are_dropped():
    board = BoardDesign(npc_subject="a", place_subject="b", item_subject="c", music_description="d")
    sheet = ArtDirectionDesign(images_style_fr="x", images_style_en="y", palette=["#AABBCC", "red", "#12345"],
                               accent="url(x)", title_font="x; } body {", board=board)
    proposal = to_codex(sheet, {"images": {"references": ["media:asset/1"]}}, 3)
    assert proposal["images"]["palette"] == ["#aabbcc"] and proposal["images"]["references"] == ["media:asset/1"]
    assert proposal["interface"] == {"accent": None, "title_font": None} and proposal["expected_revision"] == 3
    assert "gm_notes" not in proposal and "expected_revision" not in to_codex(sheet, EMPTY, None)
