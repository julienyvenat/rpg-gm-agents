"""Chansons du monde du jeu (CDC « Musique générée en local » v1.1, lot 5 : MG-12 à MG-14, §7).

La préparation écrit les paroles des chansons demandées dans le codex, depuis le lore, dans leur langue (FR ou EN) ;
un second appel, indépendant, relève les thèmes sensibles qu'elles touchent. Des paroles qui touchent une ligne sont
réécrites une fois, puis refusées. Le créateur les valide ensuite dans le Studio (codex) : gm-agents ne génère rien.
"""
import asyncio

from rpg_gm_agents.agents.prepared_media import library_track
from rpg_gm_agents.agents.songs import SYSTEM as SONG_SYSTEM
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.mcp_clients.backend import ToolResult
from rpg_gm_agents.preparation_service import PreparationService

from .test_preparer import U, FakeCodex, services

LYRICS = "[Verse 1]\nAu Sanglier d'or on boit jusqu'au matin\n[Chorus]\nLevez vos chopes, compagnons de route"


class SongCodex(FakeCodex):
    """Le codex du lot 5 : chansons en attente de paroles (`list_songs_to_write`) et leur enregistrement."""

    def __init__(self, songs=()):
        super().__init__()
        self.requests = {key: [value[0], value[0]] for key, value in self.requests.items()}  # file de scènes vide
        self.songs = {song["id"]: {"universe_id": U, "revision": 1, "status": "writing", "scene_id": "scene/dock",
                                   "description": "chant de taverne du port", "style": "folk", "lang": "fr",
                                   "note": None, "previous_lyrics": None, "lines": [], **song} for song in songs}
        self.stored = []
        self.down = False

    def handle(self, tool, args, token):
        if tool == "list_songs_to_write":
            if self.down:
                return ToolResult(False, {"error": {"code": "service_unavailable"}}, "service_unavailable")
            return {"items": [dict(s) for s in self.songs.values() if s["status"] == "writing"][:args["limit"]]}
        if tool == "store_song_lyrics":
            song = self.songs[args["song_id"]]
            assert args["universe_id"] == U and args["lyrics"]["expected_revision"] == song["revision"]
            self.stored.append(args["lyrics"])
            song.update(status="failed" if args["lyrics"].get("error_code") else "to_validate", revision=song["revision"] + 1)
            return {"id": song["id"], "status": song["status"]}
        return super().handle(tool, args, token)


def write(svc, **kw):
    return asyncio.run(PreparationService(svc).write_songs(**kw))


def test_lyrics_are_written_from_the_lore_in_the_asked_language():
    """MG-13, §7 : paroles écrites depuis le lore de la scène, dans la langue demandée ; thèmes relevés à part."""
    codex = SongCodex([{"id": "song/aaaaaaaaaaaa"}, {"id": "song/bbbbbbbbbbbb", "lang": "en", "scene_id": None,
                                                     "note": "a hymn of the lighthouse keepers"}])
    provider = FakeProvider([{"lyrics": LYRICS, "themes": ["addiction"]}, {"themes": []},
                             {"lyrics": "[Verse]\nKeepers of the light", "themes": []}, {"themes": ["gore", "nope"]}])
    report = write(services(provider, codex))
    assert [r["outcome"] for r in report] == ["written", "written"]
    first, second = codex.stored
    assert first == {"expected_revision": 1, "lyrics": LYRICS, "themes": ["addiction"]}
    assert second["themes"] == ["gore"] and second["lyrics"].startswith("[Verse]")  # thèmes relevés par le contrôle
    writing = provider.requests[0]
    assert "French" in writing.messages[0].content and writing.messages[0].content == SONG_SYSTEM.format(lang_name="French")
    prompt = writing.messages[1].content
    assert "La Côte" in prompt and "Quai des brumes" in prompt and "chant de taverne du port" in prompt
    assert "SECRET" not in prompt  # les issues de la scène ne sont jamais envoyées
    assert "English" in provider.requests[2].messages[0].content
    assert "a hymn of the lighthouse keepers" in provider.requests[2].messages[1].content
    check = provider.requests[1]
    assert check.role == "safety" and LYRICS in check.messages[1].content
    assert codex.songs["song/aaaaaaaaaaaa"]["status"] == "to_validate"


def test_lyrics_touching_a_line_are_rewritten_once_then_refused():
    """MG-14 : les lignes (thèmes retirés du scénario) sont données à l'écriture ; des paroles qui en touchent une sont
    réécrites une fois, puis refusées, jamais proposées au créateur."""
    codex = SongCodex([{"id": "song/aaaaaaaaaaaa", "lines": ["spiders-insects"]},
                       {"id": "song/bbbbbbbbbbbb", "lines": ["gore"]}])
    provider = FakeProvider([
        {"lyrics": "araignées", "themes": []}, {"themes": ["spiders-insects"]},  # le contrôle trouve la ligne
        {"lyrics": "rien de tel", "themes": []}, {"themes": []},  # réécrite : acceptée
        {"lyrics": "sang", "themes": ["gore"]}, {"themes": []},
        {"lyrics": "encore du sang", "themes": []}, {"themes": ["gore"]}])
    report = write(services(provider, codex))
    assert [r["outcome"] for r in report] == ["written", "refused"]
    assert codex.stored[0] == {"expected_revision": 1, "lyrics": "rien de tel", "themes": []}
    assert codex.stored[1] == {"expected_revision": 1, "error_code": "lyrics_touch_a_line"}
    first = provider.requests[0].messages[1].content
    assert "<lines>" in first and "spiders-insects" in first
    rewrite = provider.requests[2].messages
    assert rewrite[-2].content == "araignées" and "spiders-insects" in rewrite[-1].content


def test_a_failed_writing_is_recorded_once_and_never_blocks():
    """Modèle en panne : l'échec est enregistré (pas de nouvel essai coûteux à chaque passage, le créateur redemande
    une écriture) ; codex injoignable : rien n'est fait."""
    codex = SongCodex([{"id": "song/aaaaaaaaaaaa"}])
    report = write(services(FakeProvider([]), codex))
    assert report == [{"song_id": "song/aaaaaaaaaaaa", "outcome": "failed", "error": "fake_script_exhausted"}]
    assert codex.stored == [{"expected_revision": 1, "error_code": "generation_failed"}]
    assert write(services(FakeProvider([]), codex)) == []  # plus en attente
    codex.down = True
    assert write(services(FakeProvider([]), codex)) == []


def test_the_lyrics_never_hear_the_scenario_secrets():
    """Revue de fuite : la chanson est entendue des joueurs ; ni le scénario ni l'objectif de la scène ne sont donnés."""
    codex = SongCodex([{"id": "song/aaaaaaaaaaaa"}])
    codex.entities["scenario/light"]["data"].update(premise="SECRET_PREMISE", summary="SECRET_SUMMARY")
    codex.entities["scene/dock"]["data"]["objective"] = "SECRET_OBJECTIVE"
    provider = FakeProvider([{"lyrics": LYRICS, "themes": []}, {"themes": []}])
    write(services(provider, codex))
    prompt = "\n".join(m.content for m in provider.requests[0].messages)
    assert "SECRET" not in prompt and "Quai des brumes" in prompt
    assert "Never reveal secrets" in provider.requests[0].messages[0].content


def test_the_preparation_pass_writes_the_songs_after_the_scenes():
    codex = SongCodex([{"id": "song/aaaaaaaaaaaa"}])
    report = asyncio.run(PreparationService(services(FakeProvider([{"lyrics": LYRICS, "themes": []}, {"themes": []}]),
                                                     codex)).run())
    assert report["songs"] == [{"song_id": "song/aaaaaaaaaaaa", "outcome": "written"}]
    assert report["results"] == []  # aucune scène en file


def test_a_song_is_never_placed_as_the_music_of_a_scene():
    """Une chanson se choisit au pupitre, où la table applique les lignes des joueurs : jamais comme musique préparée."""
    song = {"id": "music/aaaaaaaaaaaa", "scene_id": "scene/dock", "asset_ref": "media:asset/1", "status": "kept",
            "song": {"id": "song/aaaaaaaaaaaa", "lang": "fr", "lyrics": LYRICS, "themes": []}}
    piece = {**song, "id": "music/bbbbbbbbbbbb", "asset_ref": "media:asset/2", "status": "to_review", "song": None}
    assert library_track({"items": [song]}, "scene/dock") is None
    assert library_track({"items": [song, piece]}, "scene/dock") == piece
