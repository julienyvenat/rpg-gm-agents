"""Médias de la préparation du scénario (CDC « Préparation du scénario en amont », lot 2 ; §13 « Préparation »,
« Banques de sons »).

Le faux rpg-media ci-dessous reproduit le contrat de la préparation de rpg-media (docs/preparation.md de media) : jobs
sans campagne rattachés à l'univers, scope de service `media:prepare`, ambiance cherchée dans une banque avec source,
licence et attribution.
"""
import asyncio

from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.db import make_engine
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.reactive import ReactiveFakeProvider
from rpg_gm_agents.mcp_clients.backend import CallableBackend, ToolResult
from rpg_gm_agents.preparation_service import PreparationService
from rpg_gm_agents.services import build_services

from .test_preparer import U, FakeCodex


class FakeMedia:
    """Jobs en mémoire ; `fail` force l'issue d'un type de job (`kind` -> code d'erreur du job)."""

    def __init__(self):
        self.jobs, self.assets, self.submitted, self.fail, self.refuse = {}, {}, [], {}, {}
        self.no_match = set()  # requêtes que la banque de sons ne sait pas satisfaire
        self.backend = CallableBackend(self.handle)

    def finish(self):
        """Le worker de media passe : chaque job en file se termine."""
        for job in self.jobs.values():
            if job["status"] != "queued":
                continue
            code = self.fail.get(job["kind"]) or ("sound_not_found" if job.get("query") in self.no_match else None)
            if code:
                job.update(status="failed", error_code=code)
                continue
            ident = f"asset/{len(self.assets):08d}-0000-4000-8000-000000000000"
            provenance = ({"source_ref": "https://sounds.invalid/cave", "source": "Fake sound bank", "license": "CC0-1.0",
                           "attribution": {"en": "Cave drips (fixture)", "fr": "Cave drips (fixture)"}}
                          if job["kind"] == "sound" else {})
            self.assets[ident] = {"id": ident, "type": {"sound": "music", "speech": "voice", "image": "scene"}[job["kind"]],
                                  "provenance": provenance, "provider": job["provider"], "campaign_ref": None}
            job.update(status="done", asset_ids=[ident])

    def handle(self, tool, args, token):
        if tool in ("generate_image", "generate_speech", "generate_sound"):
            body = args["body"]
            kind = tool.removeprefix("generate_")
            assert body["universe_ref"] == "codex:" + U and "campaign_ref" not in body
            if kind in self.refuse:
                return ToolResult(False, {"error": {"code": self.refuse[kind]}}, self.refuse[kind])
            self.submitted.append((tool, body, token))
            ident = f"job/{len(self.jobs):08d}-0000-4000-8000-000000000000"
            self.jobs[ident] = {"id": ident, "status": "queued", "asset_ids": [], "error_code": None, "kind": kind,
                                "provider": body.get("provider", "default"),
                                "query": (body.get("sound") or {}).get("query")}
            return {k: v for k, v in self.jobs[ident].items() if k != "kind"}
        if tool == "get_job":
            job = self.jobs["job/" + args["ident"]]
            return {k: v for k, v in job.items() if k != "kind"}
        if tool == "get_asset":
            return self.assets["asset/" + args["ident"]]
        raise AssertionError(f"unexpected tool {tool}")


class Tokens:
    def __init__(self):
        self.asked = []

    async def token(self, audience, scopes, *, view="gm"):
        self.asked.append((audience, tuple(scopes)))
        return "T"


def services(codex, media, provider=None, **settings):
    config = Settings(provider="fake", env="dev", limits=Limits(), preparer_media=True, **settings)
    tokens = Tokens()
    svc = build_services(settings=config, llm=LLMClient(provider or ReactiveFakeProvider(), config),
                         backends={"codex": codex.backend, "media": media.backend}, tokens=tokens,
                         engine=make_engine("sqlite://"))
    return svc, tokens


def run(svc, **kw):
    return asyncio.run(PreparationService(svc).run(**kw))


def scene(codex):
    return codex.scene_elements()


def test_scene_media_are_requested_then_attached_without_creator_action():
    codex, media = FakeCodex(), FakeMedia()
    provider = ReactiveFakeProvider()
    svc, tokens = services(codex, media, provider)
    first = run(svc, owners=[(U, "scene/dock")])
    assert first["results"][0]["outcome"] == "media_pending" and "scene/dock" in codex.pending()
    kinds = sorted(tool for tool, _, _ in media.submitted)
    # narration + 4 répliques (2 PNJ) en voix, une image, une ambiance ; jamais les textes d'attente
    assert kinds == ["generate_image", "generate_sound"] + ["generate_speech"] * 5
    elements = scene(codex)
    assert all(e["status"] == "in_progress" and e["media"]["job"] for (k, _), e in elements.items() if k not in ("waiting_text", "loot"))
    narration = next(body for tool, body, _ in media.submitted if tool == "generate_speech"
                     and body["speech"]["text"] == elements[("narration", "main")]["text"]["fr"])
    assert narration["speech"]["format"] == "wav" and narration["provider"] == "default" and narration["speech"]["lang"] == "fr"
    image = next(body for tool, body, _ in media.submitted if tool == "generate_image")
    assert image["image"] == {"type": "scene", "prompt": elements[("image", "main")]["data"]["prompt"], "width": 1536,
                              "height": 1024, "lang": "en"}
    assert image["subject_ref"] == "codex:scene/dock"  # direction artistique, lot 3 : précision de style de la scène

    media.finish()
    calls = len(provider.requests)
    second = run(svc, owners=[(U, "scene/dock")])
    assert second["results"][0]["outcome"] == "prepared" and "scene/dock" not in codex.pending()
    assert len(provider.requests) == calls  # aucun nouvel appel au modèle pour attacher les médias
    elements = scene(codex)
    for (kind, _), element in elements.items():
        if kind not in ("waiting_text", "loot"):  # ni les textes d'attente ni le butin n'ont de média
            assert element["status"] == "ready" and element["media"]["assets"], (kind, element)
    # §13 Banques de sons : l'ambiance vient d'une banque, avec source et licence enregistrées
    music = elements[("music", "main")]
    assert music["origin"] == "sound_bank" and music["license"] == {
        "source": "Fake sound bank", "license": "CC0-1.0", "attribution": "Cave drips (fixture)",
        "url": "https://sounds.invalid/cave"}
    # scope de service dédié pour les médias, sans campagne
    assert ("rpg-media", ("media:generate", "media:prepare")) in tokens.asked
    assert ("rpg-media", ("media:read", "media:prepare")) in tokens.asked
    assert all(scopes != ("media:generate",) for audience, scopes in tokens.asked if audience == "rpg-media")
    # nouvelle passe sans changement : aucun job de plus
    submitted = len(media.submitted)
    codex.save("scene/dock")
    run(svc, owners=[(U, "scene/dock")])
    assert len(media.submitted) == submitted and "scene/dock" not in codex.pending()


def test_a_text_change_redoes_only_its_media():
    codex, media = FakeCodex(), FakeMedia()
    svc, _ = services(codex, media)
    run(svc, owners=[(U, "scene/dock")])
    media.finish()
    run(svc, owners=[(U, "scene/dock")])
    before = len(media.submitted)
    codex.edit("npc/mara", body="Gardienne du port, devenue soupçonneuse depuis le naufrage.")
    run(svc, owners=[(U, "scene/dock")])
    again = [body["speech"]["text"] for _, body, _ in media.submitted[before:]]
    elements = scene(codex)
    assert sorted(again) == sorted(elements[("npc_line", f"npc/mara#{i}")]["text"]["fr"] for i in (1, 2))


def test_a_hand_corrected_element_gets_no_media_job():
    codex, media = FakeCodex(), FakeMedia()
    svc, _ = services(codex, media)
    run(svc, owners=[(U, "scene/dock")])
    codex.correct("narration", "main", "Texte écrit par la créatrice.")
    media.finish()
    run(svc, owners=[(U, "scene/dock")])
    before = len(media.submitted)
    codex.edit("location/dock", body="Le quai a brûlé ; il ne reste que des pilotis noircis.")
    run(svc, owners=[(U, "scene/dock")])
    # PS-6 : aucune génération n'est lancée pour la narration corrigée, même sa voix
    assert all(body.get("speech", {}).get("text") != "Texte écrit par la créatrice." for _, body, _ in media.submitted)
    assert len(media.submitted) > before
    # 4 répliques regénérées en voix ; aucune voix pour la narration corrigée (clé narration/main)
    assert sum(tool == "generate_speech" for tool, _, _ in media.submitted[before:]) == 4
    assert scene(codex)[("narration", "main")]["text"] == {"fr": "Texte écrit par la créatrice."}


def test_no_bank_match_marks_the_ambiance_for_review_without_blocking_the_scene():
    codex, media = MusicCodex(), FakeMedia()
    media.fail["sound"] = "sound_not_found"
    svc, _ = services(codex, media)
    for _ in range(3):  # recherche, morceau sur mesure demandé, recherche de repli
        run(svc, owners=[(U, "scene/dock")])
        media.finish()
    report = run(svc, owners=[(U, "scene/dock")])
    elements = scene(codex)
    assert elements[("music", "main")]["status"] == "error" and elements[("music", "main")]["error_code"] == "sound_not_found"
    assert elements[("narration", "main")]["status"] == "ready"
    assert "scene/dock" not in codex.pending() and report["results"][0]["errors"] == 1


def test_a_transient_failure_is_retried_on_a_later_pass():
    codex, media = FakeCodex(), FakeMedia()
    media.fail["image"] = "hub_unavailable"
    svc, _ = services(codex, media)
    run(svc, owners=[(U, "scene/dock")])
    media.finish()
    run(svc, owners=[(U, "scene/dock")])
    image = scene(codex)[("image", "main")]
    assert image["status"] == "in_progress" and "job" not in image["media"] and "scene/dock" in codex.pending()
    del media.fail["image"]
    images = sum(tool == "generate_image" for tool, _, _ in media.submitted)
    run(svc, owners=[(U, "scene/dock")])
    assert sum(tool == "generate_image" for tool, _, _ in media.submitted) == images + 1
    media.finish()
    run(svc, owners=[(U, "scene/dock")])
    assert scene(codex)[("image", "main")]["status"] == "ready" and "scene/dock" not in codex.pending()


def test_a_refused_request_is_an_error_not_a_loop():
    codex, media = FakeCodex(), FakeMedia()
    media.refuse["image"] = "service_unavailable"  # fournisseur non configuré : media refuse la demande
    svc, _ = services(codex, media)
    run(svc, owners=[(U, "scene/dock")])
    image = scene(codex)[("image", "main")]
    assert image["status"] == "error" and image["error_code"] == "service_unavailable"
    media.finish()
    run(svc, owners=[(U, "scene/dock")])
    assert "scene/dock" not in codex.pending() and sum(tool == "generate_image" for tool, _, _ in media.submitted) == 0


def test_npc_voices_are_stable_per_npc():
    codex, media = FakeCodex(), FakeMedia()
    svc, _ = services(codex, media, preparer_npc_voices=("fr_FR-a", "fr_FR-b", "fr_FR-c"),
                      preparer_narrator_voice="fr_FR-siwis-medium")
    run(svc, owners=[(U, "scene/dock")])
    elements = scene(codex)
    voices = {}
    for tool, body, _ in media.submitted:
        if tool != "generate_speech":
            continue
        text = body["speech"]["text"]
        owner = next(key for (kind, key), e in elements.items() if e.get("text", {}) and e["text"].get("fr") == text)
        voices.setdefault(owner.split("#")[0], set()).add(body["speech"]["voice_id"])
    assert voices["main"] == {"fr_FR-siwis-medium"}
    assert all(len(v) == 1 for v in voices.values()) and voices["npc/mara"] <= {"fr_FR-a", "fr_FR-b", "fr_FR-c"}


def test_media_failures_on_different_passes_never_call_the_model_again():
    """Revue : un média en échec ne renvoie pas sa partie au modèle ; la scène finit acquittée, « à revoir »."""
    codex, media = MusicCodex(), FakeMedia()
    provider = ReactiveFakeProvider()
    svc, _ = services(codex, media, provider)
    run(svc, owners=[(U, "scene/dock")])
    calls = len(provider.requests)
    media.fail["sound"] = "sound_not_found"
    for job in media.jobs.values():  # l'ambiance échoue tout de suite ; l'image est encore en cours
        if job["kind"] == "sound":
            job.update(status="failed", error_code="sound_not_found")
    run(svc, owners=[(U, "scene/dock")])
    media.fail["image"] = "content_refused"
    media.finish()
    for _ in range(4):
        run(svc, owners=[(U, "scene/dock")])
        media.finish()
    elements = scene(codex)
    assert elements[("music", "main")]["error_code"] == "sound_not_found"
    assert elements[("image", "main")]["error_code"] == "content_refused"
    assert "scene/dock" not in codex.pending() and len(provider.requests) == calls
    assert sum(tool == "generate_sound" for tool, _, _ in media.submitted) == 2  # la requête, puis le repli par le ton
    assert sum(tool == "generate_image" for tool, _, _ in media.submitted) == 1
    # une modification de la scène les redemande, elles seulement avec le reste touché
    codex.edit("scene/dock", body="La brume se déchire.")
    run(svc, owners=[(U, "scene/dock")])
    assert len(provider.requests) == calls + 1


def test_scenario_lines_of_an_npc_with_a_confirmed_voice_are_cloned_from_it():
    """CDC Identité des PNJ (lot 3) : les répliques de scénario s'enregistrent avec la voix confirmée du PNJ ; une voix
    générique de repli (GPU local arrêté) n'est pas gardée, la réplique attend le retour de la voix du PNJ."""
    codex, media = FakeCodex(), FakeMedia()
    voice = {"asset_ref": "media:asset/0000aaaa-0000-4000-8000-000000000000", "transcript": "Je suis Mara.", "lang": "fr"}
    material = codex.material
    codex.material = lambda owner: {**material(owner), "identities": {"npc/mara": {"effective": {"voice": voice}},
                                                                      "npc/ivo": {"effective": {"voice": None}}}}
    svc, _ = services(codex, media, preparer_npc_voices=("fr_FR-a",))
    run(svc, owners=[(U, "scene/dock")])
    speeches = {body["speech"]["text"]: body for tool, body, _ in media.submitted if tool == "generate_speech"}
    elements = scene(codex)
    mara = speeches[elements[("npc_line", "npc/mara#1")]["text"]["fr"]]
    assert mara["speech"]["reference_asset_id"] == "asset/0000aaaa-0000-4000-8000-000000000000"
    assert mara["speech"]["reference_text"] == "Je suis Mara." and "voice_id" not in mara["speech"]
    ivo = speeches[elements[("npc_line", "npc/ivo#1")]["text"]["fr"]]
    assert ivo["speech"]["voice_id"] == "fr_FR-a" and "reference_asset_id" not in ivo["speech"]
    # repli de media : voix générique au lieu du clone
    for job in media.jobs.values():
        if job["kind"] == "speech":
            job["provider"] = "openrouter-speech"
    media.finish()
    run(svc, owners=[(U, "scene/dock")])
    elements = scene(codex)
    assert elements[("npc_line", "npc/mara#1")]["status"] == "in_progress"
    assert "assets" not in elements[("npc_line", "npc/mara#1")]["media"]
    assert elements[("npc_line", "npc/ivo#1")]["status"] == "ready" and "scene/dock" in codex.pending()


NO_MATCH = "dock fog ambience"  # la requête du faux préparateur (llm/reactive.py : « <lieu> ambience »)


class MusicCodex(FakeCodex):
    """Le codex avec sa bibliothèque musicale (docs/music.md du codex, lot 2) : `request_universe_music` crée une demande
    suivie (rpg-media n'est jamais appelé par gm-agents pour la musique) ; `music` est rendu avec la matière de la scène."""

    def __init__(self):
        super().__init__()
        self.items, self.waiting, self.asked, self.refuse_music = [], [], [], None

    def material(self, owner_id):
        return {**super().material(owner_id), "music": {"items": list(self.items), "requests": list(self.waiting)}}

    def handle(self, tool, args, token):
        if tool == "request_universe_music":
            assert args["universe_id"] == U and token == "T"
            if self.refuse_music:
                return ToolResult(False, {"error": {"code": self.refuse_music}}, self.refuse_music)
            self.asked.append(args["request"])
            made = {"id": f"music-request/{len(self.asked):012x}", "status": "pending", "scene_id": args["request"].get("scene_id")}
            self.waiting.append(made)
            return made
        return super().handle(tool, args, token)


def track(status, ident="music/aaaaaaaaaaaa", scene_id="scene/dock"):
    return {"id": ident, "asset_ref": "media:asset/" + ident[-12:].ljust(8, "0") + "-0000-4000-8000-000000000000",
            "scene_id": scene_id, "status": status, "license": "CC-BY-4.0"}


def music_runs(media):
    return [body for tool, body, _ in media.submitted if tool == "generate_music"]


def test_a_bank_match_requests_no_generated_music():
    codex, media = MusicCodex(), FakeMedia()
    svc, _ = services(codex, media)
    run(svc, owners=[(U, "scene/dock")])
    media.finish()
    run(svc, owners=[(U, "scene/dock")])
    assert codex.asked == [] and scene(codex)[("music", "main")]["status"] == "ready"


def _first_query(codex, media):
    svc, _ = services(codex, media)
    run(svc, owners=[(U, "scene/dock")])
    return svc, next(body["sound"]["query"] for tool, body, _ in media.submitted if tool == "generate_sound")


def test_nothing_in_the_bank_requests_one_piece_from_the_codex_with_the_universe_style_and_origin_scene():
    codex, media = MusicCodex(), FakeMedia()
    svc, query = _first_query(codex, media)
    media.no_match.add(query)
    media.finish()
    run(svc, owners=[(U, "scene/dock")])  # la banque ne trouve rien : un morceau sur mesure est demandé au codex
    (request,) = codex.asked
    element = scene(codex)[("music", "main")]
    assert request["scene_id"] == "scene/dock" and request["versions"] == 3 and set(request) <= {
        "description", "style", "scene_id", "versions"}
    assert request["description"] == element["data"]["mood"]
    assert "mysterious" in request["style"] and "Côte" in request["style"]  # ton de la scène + monde de l'univers
    assert media.submitted and all(tool != "generate_music" for tool, _, _ in media.submitted)  # jamais auprès de rpg-media
    # en attendant, le morceau le plus proche de la bibliothèque libre, cherché par le ton de la scène
    run(svc, owners=[(U, "scene/dock")])
    fallback = [body["sound"]["query"] for tool, body, _ in media.submitted if tool == "generate_sound"][-1]
    assert fallback == "mystery ambience"
    media.finish()
    run(svc, owners=[(U, "scene/dock")])
    element = scene(codex)[("music", "main")]
    assert element["status"] == "ready" and element["origin"] == "sound_bank" and element["media"]["music"]["request"]
    assert "scene/dock" not in codex.pending()
    # passes suivantes : ni nouvelle demande de morceau ni nouvelle recherche
    submitted = len(media.submitted)
    codex.save("scene/dock")
    run(svc, owners=[(U, "scene/dock")])
    assert len(codex.asked) == 1 and len(media.submitted) == submitted


def test_a_request_already_pending_for_the_scene_is_not_repeated():
    codex, media = MusicCodex(), FakeMedia()
    codex.waiting.append({"id": "music-request/000000000009", "status": "pending", "scene_id": "scene/dock"})
    svc, query = _first_query(codex, media)
    media.no_match.add(query)
    for _ in range(3):
        media.finish()
        run(svc, owners=[(U, "scene/dock")])
    assert codex.asked == [] and scene(codex)[("music", "main")]["status"] == "ready"


def test_generation_unavailable_falls_back_to_the_free_library_without_blocking():
    codex, media = MusicCodex(), FakeMedia()
    codex.refuse_music = "service_unavailable"  # pas de PC de calcul : le codex ne peut pas soumettre le job
    svc, query = _first_query(codex, media)
    media.no_match.add(query)
    for _ in range(4):
        media.finish()
        run(svc, owners=[(U, "scene/dock")])
    element = scene(codex)[("music", "main")]
    assert element["status"] == "ready" and element["origin"] == "sound_bank"
    assert element["media"]["music"] == {"error": "service_unavailable"} and codex.asked == []
    assert scene(codex)[("narration", "main")]["status"] == "ready" and "scene/dock" not in codex.pending()


def test_no_close_library_piece_either_leaves_the_ambiance_to_review_not_blocking():
    codex, media = MusicCodex(), FakeMedia()
    media.fail["sound"] = "sound_not_found"
    svc, _ = services(codex, media)
    for _ in range(4):
        run(svc, owners=[(U, "scene/dock")])
        media.finish()
    element = scene(codex)[("music", "main")]
    assert element["status"] == "error" and element["error_code"] == "sound_not_found"
    assert len(codex.asked) == 1 and "scene/dock" not in codex.pending()


def test_an_anticipated_scene_never_requests_generated_music():
    codex, media = MusicCodex(), FakeMedia()
    svc, query = _first_query(codex, media)
    media.no_match.add(query)
    media.finish()
    for _ in range(3):
        run(svc, owners=[(U, "scene/dock")], priority="anticipated")
        media.finish()
    assert codex.asked == []
    assert scene(codex)[("music", "main")]["status"] == "ready"  # morceau de repli de la bibliothèque libre


def test_a_kept_piece_of_the_universe_library_replaces_the_scene_music_and_a_rejected_one_never_does():
    codex, media = MusicCodex(), FakeMedia()
    svc, query = _first_query(codex, media)
    media.no_match.add(query)
    media.finish()
    run(svc, owners=[(U, "scene/dock")])
    codex.items = [track("to_review", "music/bbbbbbbbbbbb"), track("kept", "music/aaaaaaaaaaaa"),
                   track("rejected", "music/cccccccccccc"), track("kept", "music/dddddddddddd", scene_id="scene/other")]
    codex.save("scene/dock")  # le codex remet la scène en file (raison music)
    run(svc, owners=[(U, "scene/dock")])
    element = scene(codex)[("music", "main")]
    assert element["status"] == "ready" and element["origin"] == "generated" and element["license"] is None
    assert element["media"]["assets"] == [track("kept")["asset_ref"]] and element["data"]["music_id"] == "music/aaaaaaaaaaaa"
    codex.items = [track("rejected")]  # le créateur le rejette : la banque libre redevient la source
    codex.save("scene/dock")
    run(svc, owners=[(U, "scene/dock")])
    assert scene(codex)[("music", "main")]["media"].get("assets") != [track("kept")["asset_ref"]]


def test_a_library_piece_is_used_without_any_request_when_one_fits_before_the_bank():
    codex, media = MusicCodex(), FakeMedia()
    codex.items = [track("to_review")]
    svc, _ = services(codex, media)
    run(svc, owners=[(U, "scene/dock")])
    element = scene(codex)[("music", "main")]
    assert element["media"]["assets"] == [track("to_review")["asset_ref"]] and codex.asked == []
    assert not [b for t, b, _ in media.submitted if t == "generate_sound"]


class RestyleCodex(FakeCodex):
    """File de préparation dont la scène a été relancée par « Tout regénérer » (raison `restyle`, direction artistique
    lot 4)."""
    def handle(self, tool, args, token):
        result = super().handle(tool, args, token)
        if tool == "get_preparation_queue":
            result["items"] = [{**item, "reason": "restyle" if item["owner_id"] == "scene/dock" else "saved"}
                               for item in result["items"]]
        return result


def test_a_scene_relaunched_after_a_style_change_asks_for_a_background_image_only():
    codex, media = RestyleCodex(), FakeMedia()
    svc, _ = services(codex, media)
    run(svc)
    image = next(body for tool, body, _ in media.submitted if tool == "generate_image")
    assert image["priority"] == "background" and image["subject_ref"] == "codex:scene/dock"
    assert all("priority" not in body for tool, body, _ in media.submitted if tool != "generate_image")
    codex, media = FakeCodex(), FakeMedia()  # demande ordinaire : rien ne change
    svc, _ = services(codex, media)
    run(svc)
    assert all("priority" not in body for _, body, _ in media.submitted)
