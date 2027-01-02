"""Identité des PNJ par l'architecte d'univers (CDC « Identité visuelle et sonore des PNJ », lot 3 ; §13 : fournisseur
factice, repli quand le serveur local est arrêté).

Le faux codex reproduit la file des tâches et le bloc identité de rpg-codex (docs/npc-identity.md, universe-chat.md) :
seul le créateur confirme (`confirm` ci-dessous, côté Studio), confirmer une voix met les répliques en file. Le faux
media reproduit son fournisseur local (GPU) et ses replis : image gratuite OpenRouter, voix générique quand le clonage
est impossible, conception de voix refusée sans GPU (docs/local-gpu.md, docs/speech.md de rpg-media).
"""
import asyncio

from pydantic import ValidationError

from rpg_gm_agents.agents.identity import PORTRAIT_SUFFIX, PORTRAIT_TASK, SIGNATURE_KEYS, PortraitDesign
from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.db import make_engine
from rpg_gm_agents.identity_service import IdentityService
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.reactive import ReactiveFakeProvider
from rpg_gm_agents.mcp_clients.backend import CallableBackend, ToolResult
from rpg_gm_agents.services import build_services

U = "universe/coast"


class FakeCodex:
    def __init__(self):
        self.entities = {}
        self.tasks = {}  # (kind, cible) -> tâche
        self.identities = {}
        self.clock = 0
        self.calls = []
        self.scopes = []
        self.backend = CallableBackend(self.handle)

    # ---- côté Studio ----
    def request(self, kind, target, reason="created"):
        self.clock += 1
        task = self.tasks.get((kind, target))
        if task is None:
            self.tasks[(kind, target)] = {"kind": kind, "target_id": target, "revision": 1, "processed_revision": 0,
                                          "status": "queued", "error_code": None, "result": None, "at": self.clock,
                                          "reason": reason}
        else:
            task.update(revision=task["revision"] + 1, status="queued", error_code=None, at=self.clock, reason=reason)

    def create_npc(self, ident, name, body, monster=None, **data):
        if monster:
            data["stat_block"] = {"base": {"ref": "rules:" + monster}}
        self.entities[ident] = {"id": ident, "type": "npc", "name": {"fr": name}, "body": {"fr": body}, "data": data,
                                "tags": [], "revision": 1}
        self.request("npc_portrait", ident)
        self.request("npc_voice", ident)

    def identity(self, owner):
        return self.identities.setdefault(owner, {"portrait": {}, "voice": {}, "cry": {}, "speaks": None, "lines": [],
                                                  "revision": 0})

    def confirm(self, owner, facet, candidate_id):
        """Le créateur humain retient un candidat dans le Studio (ID-3) ; une voix remet les répliques en file."""
        row = self.identity(owner)
        chosen = next(c for c in row[facet]["candidates"] if c["id"] == candidate_id)
        row[facet] = {**row[facet], "confirmed": chosen, "candidates": []}
        row["revision"] += 1
        if facet == "voice":
            self.request("npc_lines", owner, "voice_confirmed")
            for ident, entity in self.entities.items():
                if self.type_of(entity) == owner and not self.identity(ident)["voice"].get("confirmed"):
                    self.request("npc_lines", ident, "voice_confirmed")

    def relaunch(self, owner, facet, description=None, speaks=None):
        row = self.identity(owner)
        if description:
            row[facet] = {**row[facet], "description": description}
        if speaks is not None:
            row["speaks"] = speaks
        self.request({"portrait": "npc_portrait", "voice": "npc_voice", "cry": "creature_cry"}[facet], owner, "relaunch")

    def edit_line(self, owner, key, text):
        """Le créateur réécrit une réplique : son audio disparaît et l'enregistrement repart."""
        row = self.identity(owner)
        row["lines"] = [line if line["key"] != key else {"key": key, "text": {"fr": text}} for line in row["lines"]]
        self.request("npc_lines", owner, "lines_changed")

    @staticmethod
    def type_of(entity):
        ref = ((entity or {}).get("data", {}).get("stat_block") or {}).get("base", {}).get("ref", "")
        return "monster/" + ref.split("/", 1)[1] if ref.startswith("rules:monster/") else None

    def view(self, owner):
        row = self.identity(owner)
        type_id = self.type_of(self.entities.get(owner))
        inherited = self.identities.get(type_id) if type_id else None
        effective = {}
        for facet in ("portrait", "voice", "cry"):
            if row[facet].get("confirmed"):
                effective[facet] = {**row[facet]["confirmed"], "from": owner}
            elif inherited and inherited[facet].get("confirmed"):
                effective[facet] = {**inherited[facet]["confirmed"], "from": type_id}
            else:
                effective[facet] = None
        speaks = row["speaks"] if row["speaks"] is not None else (
            inherited["speaks"] if inherited and inherited["speaks"] is not None else owner.startswith("npc/"))
        voice = (effective["voice"] or {}).get("asset_ref")
        lines = [{**line, "status": "text_only" if not line.get("asset_ref") else
                  "ready" if line.get("voice_asset_ref") == voice else "stale"} for line in row["lines"]]
        return {"owner_id": owner, "speaks": speaks, **{f: {"description": row[f].get("description"),
                "candidates": row[f].get("candidates", []), "confirmed": row[f].get("confirmed")} for f in ("portrait", "voice", "cry")},
                "lines": lines, "effective": effective, "type_id": type_id, "revision": row["revision"]}

    def pending(self, kind=None):
        return sorted(target for (k, target), task in self.tasks.items()
                      if task["revision"] > task["processed_revision"] and kind in (None, k))

    # ---- outils MCP du codex ----
    def handle(self, tool, args, token):
        self.calls.append((tool, args))
        if tool == "get_task_queue":
            items = sorted((t for t in self.tasks.values() if t["revision"] > t["processed_revision"]
                            and t["kind"] == args.get("kind", t["kind"])), key=lambda t: t["at"])
            return {"items": [{"universe_id": U, **{k: v for k, v in t.items() if k != "at"}}
                              for t in items][:args.get("limit", 20)]}
        if tool == "get_task_material":
            assert args["universe_id"] == U
            target = self.entities.get(args["target_id"])
            return {"universe": {"id": U, "name": {"fr": "La Côte"}, "description": {"fr": "Une côte battue par les vents."}},
                    "task": self.tasks[(args["kind"], args["target_id"])], "target": target, "related": [],
                    "identity": self.view(args["target_id"])}
        if tool == "report_universe_task":
            task, report = self.tasks[(args["kind"], args["target_id"])], args["report"]
            if report["request_revision"] > task["revision"]:
                return ToolResult(False, {"error": {"code": "conflict"}}, "conflict")
            assert (report["status"] == "error") == bool(report.get("error_code"))
            task.update(status=report["status"], error_code=report.get("error_code"))
            if report["status"] == "ready":
                task["result"] = report.get("result")
            if report["status"] != "in_progress" and report["request_revision"] > task["processed_revision"]:
                task["processed_revision"] = report["request_revision"]
            if report["status"] == "error" and report["request_revision"] == 0:
                self.clock += 1
                task["at"] = self.clock
            return dict(task)
        if tool == "propose_npc_identity":
            proposal, row = args["proposal"], self.identity(args["owner_id"])
            assert 1 <= len(proposal["candidates"]) <= 5
            facet = row[proposal["facet"]]
            serial = facet.get("serial", 0)
            candidates = list(facet.get("candidates", []))
            for candidate in proposal["candidates"]:
                assert candidate["asset_ref"].startswith("media:asset/")
                serial += 1
                candidates.append({"id": str(serial), **candidate})
            row[proposal["facet"]] = {**facet, "serial": serial, "candidates": candidates[-10:],
                                      **({"description": proposal["description"]} if "description" in proposal else {})}
            row["revision"] += 1
            return self.view(args["owner_id"])
        if tool == "set_npc_lines":
            row, submit = self.identity(args["owner_id"]), args["submit"]
            lines = {line["key"]: line for line in row["lines"]}
            for line in submit["lines"]:
                assert ("asset_ref" in line) == ("voice_asset_ref" in line)
                lines[line["key"]] = line
            for key in submit["retire"]:
                lines.pop(key, None)
            row["lines"] = list(lines.values())
            row["revision"] += 1
            return self.view(args["owner_id"])
        raise AssertionError(f"unexpected tool {tool}")


class FakeMedia:
    """Jobs de préparation en mémoire. `gpu` : le serveur local répond ; sinon les replis de rpg-media s'appliquent."""

    def __init__(self):
        self.jobs, self.assets, self.submitted = {}, {}, []
        self.gpu = True
        self.backend = CallableBackend(self.handle)

    def finish(self):
        for job in self.jobs.values():
            if job["status"] == "queued":
                ident = f"asset/{len(self.assets):08d}-0000-4000-8000-000000000000"
                provenance = ({"source": "BigSoundBank", "license": "CC0-1.0", "source_ref": "https://bigsoundbank.com/0001",
                               "attribution": {"fr": "Sanglier (BigSoundBank)", "en": "Boar (BigSoundBank)"}}
                              if job["kind"] == "sound" else {})
                self.assets[ident] = {"id": ident, "provenance": provenance, "display_title": "Grognement de sanglier"}
                job.update(status="done", asset_ids=[ident])

    def handle(self, tool, args, token):
        if tool.startswith("generate_"):
            body, kind = args["body"], tool.removeprefix("generate_")
            assert body["universe_ref"] == "codex:" + U and "campaign_ref" not in body
            speech = body.get("speech") or {}
            if kind == "image":
                provider = "local-image" if self.gpu else "openrouter-image"
            elif kind == "sound":
                provider = "sound-banks"
            elif speech.get("voice_design"):
                if not self.gpu:  # la conception de voix n'existe qu'en local
                    return ToolResult(False, {"error": {"code": "provider_unavailable"}}, "provider_unavailable")
                provider = "local-speech"
            else:
                provider = "local-speech" if self.gpu else "openrouter-speech"  # repli : voix générique, sans clonage
            self.submitted.append((tool, body))
            ident = f"job/{len(self.jobs):08d}-0000-4000-8000-000000000000"
            self.jobs[ident] = {"id": ident, "status": "queued", "asset_ids": [], "error_code": None, "kind": kind,
                                "provider": provider, "model": "fake-model"}
            return {k: v for k, v in self.jobs[ident].items() if k != "kind"}
        if tool == "get_job":
            return {k: v for k, v in self.jobs["job/" + args["ident"]].items() if k != "kind"}
        if tool == "get_asset":
            return self.assets["asset/" + args["ident"]]
        raise AssertionError(f"unexpected tool {tool}")


class Tokens:
    def __init__(self):
        self.scopes = []

    async def token(self, audience, scopes, *, view="gm"):
        self.scopes.append((audience, tuple(scopes)))
        return "T"


def setup(**settings):
    codex, media, provider, tokens = FakeCodex(), FakeMedia(), ReactiveFakeProvider(), Tokens()
    cfg = Settings(provider="fake", env="dev", limits=Limits(), **settings)
    svc = build_services(settings=cfg, llm=LLMClient(provider, cfg), backends={"codex": codex.backend, "media": media.backend},
                         tokens=tokens, engine=make_engine("sqlite://"))
    return codex, media, provider, tokens, IdentityService(svc)


def run(service, **kw):
    return asyncio.run(service.run(**kw))


def settle(service, media, passes=4):
    reports = []
    for _ in range(passes):
        reports.append(run(service))
        media.finish()
    return reports


def test_a_new_npc_gets_portrait_and_voice_candidates_and_nothing_is_confirmed():
    codex, media, provider, tokens, service = setup()
    codex.create_npc("npc/mara", "Mara", "Vieille gardienne du port, méfiante et rieuse.", role="gardienne")
    first = run(service)
    assert first["counts"] == {"in_progress": 2} and first["in_flight"] == 2
    assert {codex.tasks[k]["status"] for k in codex.tasks} == {"in_progress"}
    media.finish()
    second = run(service)
    assert second["counts"] == {"proposed": 2} and codex.pending() == []
    view = codex.view("npc/mara")
    portraits, voices = view["portrait"]["candidates"], view["voice"]["candidates"]
    assert len(portraits) == 3 and len(voices) == 3  # plusieurs propositions, une par seed
    assert view["portrait"]["confirmed"] is None and view["voice"]["confirmed"] is None  # ID-3 : rien de définitif
    assert len({c["seed"] for c in portraits}) == 3 and all("Mara" in c["prompt"] for c in portraits)
    assert all(c["provider"] == "local-image" for c in portraits)  # GPU local disponible : coût nul
    assert all(c["transcript"].startswith("Je suis Mara") and c["lang"] == "fr" for c in voices)
    assert "Mara" in view["portrait"]["description"] and view["voice"]["description"].startswith("Voice of Mara")
    images = [body for tool, body in media.submitted if tool == "generate_image"]
    assert all(b["image"]["type"] == "portrait" and b["provider"] == "default" for b in images)
    # Direction artistique, lot 3 (DAU-12) : media lit la précision de style du PNJ.
    assert images and all(b["subject_ref"] == "codex:npc/mara" for b in images)
    speeches = [body["speech"] for tool, body in media.submitted if tool == "generate_speech"]
    assert all(s["voice_design"] and s["format"] == "wav" and "reference_asset_id" not in s for s in speeches)
    assert codex.tasks[("npc_portrait", "npc/mara")]["result"] == {"candidates": [c["asset_ref"] for c in portraits]}
    # l'architecte ne confirme rien et n'écrit qu'avec le scope de service de la préparation
    assert not any(tool == "confirm" for tool, _ in codex.calls)
    assert {s for s in tokens.scopes if s[0] == "rpg-codex"} == {("rpg-codex", ("codex:prepare",))}
    assert {r.role for r in provider.requests} == {"architect"} and len(provider.requests) == 2


def test_a_relaunch_follows_the_creators_description_and_keeps_the_confirmed_choice():
    codex, media, provider, _, service = setup()
    codex.create_npc("npc/mara", "Mara", "Vieille gardienne du port.")
    settle(service, media, 2)
    codex.confirm("npc/mara", "portrait", "2")
    seeds = {c["seed"] for c in codex.identities["npc/mara"]["portrait"].get("candidates", [])}
    codex.relaunch("npc/mara", "portrait", description="Cicatrice sur la joue gauche, foulard rouge")
    settle(service, media, 2)
    view = codex.view("npc/mara")
    assert view["portrait"]["confirmed"]["id"] == "2"  # ID-4 : l'ancien choix reste jusqu'au remplacement
    fresh = view["portrait"]["candidates"]
    assert len(fresh) == 3 and all("Cicatrice sur la joue gauche" in c["prompt"] for c in fresh)
    assert not seeds & {c["seed"] for c in fresh}  # une relance donne d'autres candidats
    # la description plus précise du créateur n'est jamais remplacée par celle du modèle
    assert view["portrait"]["description"] == "Cicatrice sur la joue gauche, foulard rouge"


def test_confirmed_voice_records_ten_personal_signature_lines_by_cloning():
    codex, media, provider, _, service = setup()
    codex.create_npc("npc/mara", "Mara", "Vieille gardienne du port, méfiante et rieuse.")
    settle(service, media, 2)
    codex.confirm("npc/mara", "voice", "2")
    voice = codex.view("npc/mara")["effective"]["voice"]
    assert codex.pending() == ["npc/mara"]  # npc_lines
    reports = settle(service, media, 2)
    assert reports[-1]["counts"] == {"recorded": 1} and codex.pending() == []
    lines = codex.view("npc/mara")["lines"]
    assert [line["key"] for line in lines] == list(SIGNATURE_KEYS)
    assert all(line["status"] == "ready" and line["voice_asset_ref"] == voice["asset_ref"] for line in lines)
    assert all("Mara" in line["text"]["fr"] for line in lines)
    clones = [body["speech"] for tool, body in media.submitted if tool == "generate_speech" and "reference_asset_id" in body["speech"]]
    assert len(clones) == 10
    assert {(s["reference_asset_id"], s["reference_text"]) for s in clones} == {
        (voice["asset_ref"].removeprefix("media:"), voice["transcript"])}
    # peur, colère et menace sont dites avec leur émotion (marqueur de Fish Speech côté media), les autres sans
    key_of = {line["text"]["fr"]: line["key"] for line in lines}
    emotions = {key_of[s["text"]]: s.get("emotion") for s in clones}
    assert {k: e for k, e in emotions.items() if e} == {"fear": "fear", "anger": "anger", "threat": "threat"}
    assert codex.tasks[("npc_lines", "npc/mara")]["result"] == {"lines": 10, "recorded": 10}
    # le créateur réécrit une réplique : elle seule est réenregistrée, sans nouvel appel au modèle
    calls = len(provider.requests)
    codex.edit_line("npc/mara", "threat", "Encore un pas et je sonne la cloche.")
    settle(service, media, 2)
    lines = {line["key"]: line for line in codex.view("npc/mara")["lines"]}
    assert lines["threat"]["text"] == {"fr": "Encore un pas et je sonne la cloche."} and lines["threat"]["status"] == "ready"
    assert len(provider.requests) == calls and len(media.submitted) == 3 + 3 + 10 + 1


def test_a_line_rewritten_by_the_creator_during_recording_is_never_overwritten():
    codex, media, _, _, service = setup()
    codex.create_npc("npc/mara", "Mara", "Gardienne du port.")
    settle(service, media, 2)
    codex.confirm("npc/mara", "voice", "1")
    run(service)  # textes écrits par le modèle, enregistrements en cours
    codex.identity("npc/mara")["lines"] = [{"key": "greeting", "text": {"fr": "Salut, étrangers."}}]
    media.finish()
    run(service)
    lines = {line["key"]: line for line in codex.view("npc/mara")["lines"]}
    assert lines["greeting"] == {"key": "greeting", "text": {"fr": "Salut, étrangers."}, "status": "text_only"}
    assert lines["farewell"]["status"] == "ready"


def test_local_server_down_waits_without_new_model_calls_then_completes():
    """§13 : repli quand le serveur local est arrêté. Portrait : image gratuite de repli. Voix : la conception attend le
    GPU (lot nocturne) ; une réplique clonée retombée sur une voix générique n'est pas gardée, elle attend aussi."""
    codex, media, provider, _, service = setup()
    media.gpu = False
    codex.create_npc("npc/mara", "Mara", "Gardienne du port.")
    reports = settle(service, media, 3)
    assert codex.view("npc/mara")["portrait"]["candidates"][0]["provider"] == "openrouter-image"
    voice_task = codex.tasks[("npc_voice", "npc/mara")]
    assert voice_task["status"] == "error" and voice_task["error_code"] == "provider_unavailable"
    assert codex.pending() == ["npc/mara"]  # toujours en file : pas une erreur définitive
    assert [r["counts"].get("waiting") for r in reports] == [1, 1, 1]
    assert len(provider.requests) == 2  # la description de voix n'est pas redemandée au modèle
    media.gpu = True
    settle(service, media, 2)
    assert len(codex.view("npc/mara")["voice"]["candidates"]) == 3 and codex.pending() == []
    codex.confirm("npc/mara", "voice", "1")
    media.gpu = False
    settle(service, media, 2)
    lines = codex.view("npc/mara")["lines"]
    assert len(lines) == 10 and {line["status"] for line in lines} == {"text_only"}  # texte seul, jamais une autre voix
    assert codex.tasks[("npc_lines", "npc/mara")]["error_code"] == "voice_fallback" and codex.pending() == ["npc/mara"]
    media.gpu = True
    settle(service, media, 2)
    assert {line["status"] for line in codex.view("npc/mara")["lines"]} == {"ready"} and codex.pending() == []


def test_a_mute_creature_type_gets_a_bank_cry_and_no_voice():
    codex, media, provider, _, service = setup()
    codex.relaunch("monster/boar", "voice", speaks=False)
    codex.relaunch("monster/boar", "cry", description="sanglier")
    settle(service, media, 2)
    assert codex.tasks[("npc_voice", "monster/boar")]["result"] == {"skipped": "silent"}
    cry = codex.view("monster/boar")["cry"]["candidates"]
    assert len(cry) == 1 and cry[0]["license"] == {"source": "BigSoundBank", "license": "CC0-1.0",
                                                   "attribution": "Sanglier (BigSoundBank)",
                                                   "url": "https://bigsoundbank.com/0001"}
    sounds = [body["sound"] for tool, body in media.submitted if tool == "generate_sound"]
    assert sounds == [{"query": "sanglier", "lang": "fr", "category": "cry"}]
    assert provider.requests == [] and codex.pending() == []


def test_npcs_without_their_own_voice_record_lines_with_their_creature_type_voice():
    codex, media, _, _, service = setup()
    codex.relaunch("monster/goblin", "voice", description="Voix aiguë, rapide, ricanante", speaks=True)
    settle(service, media, 2)
    codex.create_npc("npc/grik", "Grik", "Gobelin chef de bande.", monster="monster/goblin")
    codex.confirm("monster/goblin", "voice", "1")
    assert "npc/grik" in codex.pending("npc_lines") and "monster/goblin" in codex.pending("npc_lines")
    settle(service, media, 3)
    goblin = codex.view("monster/goblin")["effective"]["voice"]["asset_ref"]
    grik = codex.view("npc/grik")["lines"]
    assert len(grik) == 10 and {line["voice_asset_ref"] for line in grik} == {goblin}


def test_batch_of_one_universe_and_until_done_stops_when_nothing_moves():
    codex, media, _, _, service = setup()
    for name in ("mara", "ivo", "lena"):
        codex.create_npc(f"npc/{name}", name.title(), "Habitant du port.")

    async def batch():
        async def worker():
            while True:
                await asyncio.sleep(0)
                media.finish()
        helper = asyncio.create_task(worker())
        try:
            return await service.watch(universe=U, until_done=True, poll=0, interval=0)
        finally:
            helper.cancel()
    passes = asyncio.run(batch())
    assert codex.pending() == [] and service.work == {} and passes <= 4
    assert run(service, universe="universe/other")["results"] == []


def test_identity_settings_from_env():
    from rpg_gm_agents.config import ConfigError
    env = {"LLM_PROVIDER": "fake", "GM_AGENTS_IDENTITY_CANDIDATES": "5", "GM_AGENTS_IDENTITY_IMAGE_PROVIDER": "fake-image",
           "GM_AGENTS_IDENTITY_SPEECH_PROVIDER": "fake-speech"}
    cfg = Settings.from_env(env)
    assert (cfg.identity_candidates, cfg.identity_image_provider, cfg.identity_speech_provider) == (5, "fake-image", "fake-speech")
    assert Settings.from_env({"LLM_PROVIDER": "fake"}).identity_image_provider == "default"
    for value in ("0", "6", "trois"):
        try:
            Settings.from_env({"LLM_PROVIDER": "fake", "GM_AGENTS_IDENTITY_CANDIDATES": value})
        except ConfigError as exc:
            assert exc.reason == "bad_identity_candidates"
        else:
            raise AssertionError(value)


def test_review_queue_alternates_kinds_and_forgets_deleted_targets():
    codex, media, _, _, service = setup()
    for index in range(4):
        codex.create_npc(f"npc/n{index}", f"N{index}", "Habitant.")
    codex.relaunch("monster/boar", "cry", description="sanglier")
    report = run(service, limit=3)
    assert [r["kind"] for r in report["results"]] == ["npc_portrait", "npc_voice", "creature_cry"]
    # un PNJ supprimé pendant sa génération : sa tâche sort de la file, son travail en mémoire est oublié
    assert ("universe/coast", "npc_portrait", "npc/n0") in service.work
    del codex.tasks[("npc_portrait", "npc/n0")]
    run(service, limit=1)
    assert ("universe/coast", "npc_portrait", "npc/n0") not in service.work


def test_review_lines_that_media_cannot_clone_end_in_error_and_unreadable_jobs_do_not_spin():
    codex, media, _, _, service = setup()
    codex.create_npc("npc/mara", "Mara", "Gardienne du port.")
    settle(service, media, 2)
    codex.confirm("npc/mara", "voice", "1")
    original = media.handle

    def refuse(tool, args, token):
        if tool == "generate_speech" and "reference_asset_id" in args["body"]["speech"]:
            return ToolResult(False, {"error": {"code": "reference_not_found"}}, "reference_not_found")
        return original(tool, args, token)
    media.backend.handler = refuse
    report = run(service)
    assert report["counts"] == {"failed": 1}
    task = codex.tasks[("npc_lines", "npc/mara")]
    assert task["status"] == "error" and task["error_code"] == "reference_not_found" and codex.pending() == []
    assert len(codex.view("npc/mara")["lines"]) == 10  # les textes sont gardés
    # un job devenu illisible (purgé) clôt la tâche au lieu de tourner sans fin
    media.backend.handler = original
    codex.relaunch("npc/mara", "portrait")
    run(service)

    def purged(tool, args, token):
        if tool == "get_job":
            return ToolResult(False, {"error": {"code": "not_found"}}, "not_found")
        return original(tool, args, token)
    media.backend.handler = purged
    assert run(service)["counts"] == {"failed": 1} and codex.pending() == []


def test_each_location_of_the_task_list_gets_an_image_without_creator_confirmation():
    """CDC « Créer un univers par chat », lot 4 (UC-17, UC-18) : la liste de tâches lance aussi l'image de chaque lieu ;
    le modèle décrit le lieu, rpg-media génère l'image (format scène), la tâche est prête avec ses références."""
    codex, media, provider, tokens, service = setup()
    codex.entities["location/port"] = {"id": "location/port", "type": "location", "name": {"fr": "Port-Sel"},
                                       "body": {"fr": "Un port de pêcheurs envahi par les salines."}, "data": {}, "tags": [],
                                       "revision": 1}
    codex.request("location_image", "location/port")
    first = run(service)
    assert first["counts"] == {"in_progress": 1}
    media.finish()
    second = run(service)
    assert second["counts"] == {"generated": 1} and codex.pending() == []
    (tool, body), = media.submitted
    assert tool == "generate_image" and body["provider"] == "default"
    assert (body["image"]["type"], body["image"]["width"], body["image"]["height"]) == ("scene", 1536, 1024)
    assert "Port-Sel" in body["image"]["prompt"] and body["subject_ref"] == "codex:location/port"
    result = codex.tasks[("location_image", "location/port")]["result"]
    assert result["assets"] == ["media:asset/00000000-0000-4000-8000-000000000000"]
    assert "Port-Sel" in result["description"] and result["prompt"] == body["image"]["prompt"]
    assert not any(tool == "propose_npc_identity" for tool, _ in codex.calls)  # pas de bloc identité pour un lieu
    assert [r.response_schema["title"] for r in provider.requests] == ["PlaceDesign"]


def test_the_portrait_prompt_is_composed_from_a_short_subject_and_the_world_style():
    """YVE-501 : le modèle écrit `subject` et `world_style`, le code assemble le prompt court envoyé à media."""
    assert "subject" in PORTRAIT_TASK and "world_style" in PORTRAIT_TASK and "<world>" in PORTRAIT_TASK
    assert "gender" in PORTRAIT_TASK and "age" in PORTRAIT_TASK and "40 words" in PORTRAIT_TASK
    codex, media, provider, _, service = setup()
    codex.create_npc("npc/mara", "Mara", "Vieille gardienne du port.")
    settle(service, media, 2)
    prompts = {body["image"]["prompt"] for tool, body in media.submitted if tool == "generate_image"}
    assert len(prompts) == 1
    (prompt,) = prompts
    assert prompt.startswith("adult human, Mara, ") and "Vieille gardienne du port" in prompt
    assert prompt.endswith(f", grim low-fantasy, painterly, {PORTRAIT_SUFFIX}")
    assert {c["prompt"] for c in codex.view("npc/mara")["portrait"]["candidates"]} == prompts


def test_a_portrait_subject_or_world_style_over_the_limit_is_refused():
    ok = {"description": "Mara.", "subject": "old woman", "world_style": "grim low-fantasy"}
    PortraitDesign(**ok)
    for field, size in (("subject", 301), ("world_style", 161)):
        try:
            PortraitDesign(**{**ok, field: "x" * size})
        except ValidationError:
            continue
        raise AssertionError(f"{field} of {size} characters accepted")


def test_a_portrait_job_failed_on_the_daily_quota_waits_without_new_model_calls():
    codex, media, provider, _, service = setup()
    codex.create_npc("npc/mara", "Mara", "Gardienne du port.")
    run(service)
    for job in media.jobs.values():
        if job["kind"] == "image":
            job.update(status="failed", error_code="daily_quota_exhausted")
    media.finish()
    calls = len(provider.requests)
    run(service)
    assert codex.tasks[("npc_portrait", "npc/mara")]["error_code"] == "daily_quota_exhausted"
    assert codex.pending("npc_portrait") == ["npc/mara"]  # en attente, pas perdu
    assert len(provider.requests) == calls


def test_a_location_relaunched_after_a_style_change_asks_for_a_background_image():
    """Direction artistique, lot 4 (§7) : une tâche relancée par « Tout regénérer » (raison `restyle`) envoie son image en
    priorité « background » : rpg-media la sert après les autres, hors partie ; une tâche ordinaire ne change pas."""
    codex, media, _, _, service = setup()
    for slug, name in (("port", "Port-Sel"), ("cove", "Anse")):
        codex.entities[f"location/{slug}"] = {"id": f"location/{slug}", "type": "location", "name": {"fr": name},
                                              "body": {"fr": "Un port."}, "data": {}, "tags": [], "revision": 1}
    codex.request("location_image", "location/port", reason="restyle")
    codex.request("location_image", "location/cove")
    run(service)
    priorities = {body["subject_ref"]: body.get("priority") for _, body in media.submitted}
    assert priorities == {"codex:location/port": "background", "codex:location/cove": None}
