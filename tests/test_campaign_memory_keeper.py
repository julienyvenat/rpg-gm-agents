"""IA de mémoire de campagne (CDC mémoire, lot 1 : MC-1 à MC-4, MC-6 ; §13 « après une séance de démo » et « entrée
corrigée par le MJ jamais réécrite »). Faux fournisseur réactif, faux hub qui reproduit `record` du hub (clé stable,
entrée corrigée protégée), faux codex avec le scénario du Phare des Brumes."""
import asyncio
import copy
import uuid

from sqlmodel import Session

from rpg_gm_agents.agents.memory_keeper import Observation, Planned, entry_key, missed_places, records
from rpg_gm_agents.config import Settings
from rpg_gm_agents.db import CampaignMemoryCursor
from rpg_gm_agents.errors import ConfigError
from rpg_gm_agents.llm.reactive import ReactiveFakeProvider
from rpg_gm_agents.mcp_clients.backend import CallableBackend, ToolResult
from rpg_gm_agents.table_dice import TableLink
from tests.support.env import Env

CAMP = "campaign/" + str(uuid.uuid4())
HUB_SESSION = str(uuid.uuid4())
SCENES = [("scene/quai", "location/quai", ["npc/maelle"]), ("scene/village", "location/village", ["npc/tobias"]),
          ("scene/phare", "location/phare", ["npc/gardien"]), ("scene/grotte", "location/grotte", [])]
NAMES = {"location/quai": "le quai", "location/village": "le village de Brumevent", "location/phare": "le phare",
         "location/grotte": "la grotte", "npc/maelle": "Maëlle", "npc/tobias": "Tobias", "npc/gardien": "le gardien"}
DEMO = ("Je débarque sur le quai et je salue Maëlle, merci pour la traversée.", "Je monte directement au phare.",
        "Je me demande où est passé le gardien.", "Je promets à Maëlle de revenir avant la nuit.")


class FakeHub:
    """Mêmes règles que `rpg_hub.core.memory.Memory.record` : upsert par clé, entrée corrigée par le MJ protégée."""

    def __init__(self, *, state="running", scenario="codex:scenario/phare-des-brumes"):
        self.entries: dict[str, dict] = {}
        self.calls: list[tuple[str, dict]] = []
        self.state, self.scenario, self.down = state, scenario, False
        self.sessions = {HUB_SESSION}
        self.logs: dict[str, list[dict]] = {}  # journal des séances de MJ humain (read_log)
        self.clock = 0

    def handler(self, tool, args, token):
        self.calls.append((tool, copy.deepcopy(args)))
        if self.down:
            return ToolResult(False, {"error": {"code": "service_unavailable"}}, "service_unavailable")
        assert args.get("ident") in {CAMP.removeprefix("campaign/"), *self.sessions}
        if tool == "get_session_context":
            # Même forme que `SessionContext` du hub (rpg-hub#12 : `scenario_ref` du lancement de la partie).
            return {"session": {"id": "session/" + HUB_SESSION, "state": self.state}, "campaign_ref": CAMP, "gm_type": "ai",
                    "scenario_ref": self.scenario}
        if tool == "read_log":
            rows = self.logs.get(args["ident"], [])
            return {"items": copy.deepcopy(rows[args["offset"]:args["offset"] + args["limit"]]), "total": len(rows),
                    "limit": args["limit"], "offset": args["offset"]}
        if tool == "search_memory":
            rows = sorted(self.entries.values(), key=lambda e: -e["clock"])
            rows = [r for r in rows if args.get("kind") in (None, r["kind"])]
            page = rows[args.get("offset", 0):args.get("offset", 0) + args.get("limit", 50)]
            return {"items": copy.deepcopy(page), "total": len(rows)}
        if tool == "record_memory":
            body = dict(args["body"])
            assert set(body) <= {"key", "kind", "title", "text", "attitude", "subject_ref", "scene_ref", "status", "lang",
                                 "session_id"} and body["session_id"] in self.sessions
            key, fields = body.pop("key"), {k: v for k, v in body.items() if k != "session_id"}
            fields["session_ref"] = "session/" + body["session_id"]  # le hub réécrit la séance à chaque mise à jour
            row = self.entries.get(key)
            self.clock += 1
            if row is None:
                row = self.entries[key] = {"key": key, **fields, "gm_corrected": False, "removed": False, "version": 1,
                                           "ai_pending": None, "clock": self.clock}
                return {"entry": copy.deepcopy(row), "outcome": "created"}
            if row["gm_corrected"]:
                proposal = {k: v for k, v in fields.items() if row.get(k) != v}
                if proposal:
                    row["ai_pending"] = proposal
                return {"entry": copy.deepcopy(row), "outcome": "protected"}
            if row["kind"] != fields["kind"]:
                return ToolResult(False, {"error": {"code": "conflict"}}, "conflict")
            if all(row.get(k) == v for k, v in fields.items()):
                return {"entry": copy.deepcopy(row), "outcome": "unchanged"}
            row.update(fields, version=row["version"] + 1, clock=self.clock)
            return {"entry": copy.deepcopy(row), "outcome": "updated"}
        raise AssertionError(f"unexpected hub tool {tool}")

    def correct(self, key, **changes):
        """Correction du MJ (vue mémoire de la table, lot 3)."""
        self.entries[key].update(changes, gm_corrected=True, ai_pending=None)

    def by_kind(self, kind):
        return {e["subject_ref"] or e["key"]: e for e in self.entries.values() if e["kind"] == kind}


def codex(previous):
    def handler(tool, args, token):
        if tool == "list_scenes":
            assert args["scenario_id"] == "scenario/phare-des-brumes" and args["universe_id"] == "universe/aria"
            # Noms localisés comme les sert le vrai codex : {"text", "content_lang"}.
            items = [{"id": sid, "type": "scene", "name": {"text": sid.split("/")[1], "content_lang": "fr"},
                      "data": {"location_id": loc, "npc_ids": npcs}}
                     for sid, loc, npcs in SCENES]
            return {"items": items, "total": len(items)}
        if tool in ("get_location", "get_npc"):
            ident = args.get("location_id") or args.get("npc_id")
            found = {"id": ident, "name": {"text": NAMES[ident], "content_lang": "fr"}}
            return {"location": found, "relations": {"items": [], "total": 0}} if tool == "get_location" else found
        return previous.handler(tool, args, token) if hasattr(previous, "handler") else previous.call(tool, args)
    return CallableBackend(handler)


def env(tmp_path, **settings):
    e = Env(tmp_path, provider=ReactiveFakeProvider(),
            members={("user/mj", CAMP): "gm", ("user/ana", CAMP): "player", ("service/table", CAMP): "gm"},
            settings_over={"memory_sweep_s": 0, **settings})
    for pc in (e.pc, e.pc2):
        e.world.characters.sheets[pc]["campaign_ref"] = CAMP
    e.hub = FakeHub()
    e.services.registry._backends["hub"] = CallableBackend(e.hub.handler)
    e.services.registry._tokens._tokens["rpg-hub"] = "T-hub"
    e.services.registry._backends["codex"] = codex(e.services.registry._backends["codex"])
    return e


def headers(e, who="mj"):
    # gm-agents:run : clôture et relevé d'une session liée à une table (même règle que /close)
    return e.h(who, campaigns={CAMP: "gm" if who == "mj" else "player"}, scope=("gm-agents:turn", "gm-agents:run"))


def play(e, texts, lang="fr"):
    created = e.client.post("/api/v1/sessions", headers=headers(e), json={
        "campaign_ref": CAMP, "universe_ref": "codex:universe/aria", "edition_id": "dnd5e-srd-5.2.1", "lang": lang,
        "character_refs": [f"characters:character/{e.pc}", f"characters:character/{e.pc2}"]})
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    for text in texts:
        r = e.turn(sid, text=text, extra=headers(e))
        assert r.status_code == 200 and "turn.completed" in r.text, r.text[-400:]
    return sid


def link(e, sid):
    """La table liée porte l'UUID de la session du hub (relevé seulement pour une partie ouverte depuis le hub)."""
    with Session(e.services.engine) as db:
        db.add(TableLink(session_id=sid, table_session_id=HUB_SESSION, campaign_ref=CAMP))
        db.commit()


def memory_requests(e):
    return [r for r in e.provider.requests if r.role == "memory"]


# ---------- §13 : après une séance de démo, la mémoire est remplie sans action du MJ ----------
def test_demo_session_fills_the_memory_without_any_gm_action(tmp_path):
    e = env(tmp_path)
    sid = play(e, DEMO)
    assert not memory_requests(e)  # sous le seuil de lot : rien pendant la partie, aucun appel par message
    link(e, sid)
    closed = e.client.post(f"/api/v1/sessions/{sid}/close", headers=headers(e))
    assert closed.status_code == 200 and closed.json()["status"] == "closed"  # la clôture n'attend pas l'IA de mémoire
    e.drain()
    hub = e.hub
    npcs, visited, missed = hub.by_kind("npc"), hub.by_kind("place_visited"), hub.by_kind("place_missed")
    assert set(npcs) == {"codex:npc/maelle", "codex:npc/gardien"}
    assert npcs["codex:npc/maelle"]["attitude"] == "friendly" and npcs["codex:npc/gardien"]["attitude"] == "indifferent"
    assert set(visited) == {"codex:location/quai", "codex:location/phare"}
    # Le village a été dépassé (le groupe est monté au phare) ; la grotte n'est pas encore atteinte : pas ratée.
    assert set(missed) == {"codex:location/village"} and missed["codex:location/village"]["status"] == "open"
    leads, promises = hub.by_kind("lead"), hub.by_kind("promise")
    assert [lead["status"] for lead in leads.values()] == ["open"] and "gardien" in next(iter(leads.values()))["title"]
    assert len(promises) == 1 and "revenir" in next(iter(promises.values()))["title"]
    assert all(entry["key"].startswith("ai/") and entry["lang"] == "fr" for entry in hub.entries.values())
    # jamais de correction ; get_table_limits : limites de la table lues par la narration (garde-fous)
    assert {tool for tool, _ in hub.calls} <= {"get_session_context", "search_memory", "record_memory", "get_table_limits"}
    status = e.client.get(f"/api/v1/sessions/{sid}/memory", headers=headers(e)).json()
    assert status["final_done"] and status["pending_messages"] == 0 and status["last_outcome"] == "recorded"
    assert status["scenario_ref"] == "scenario/phare-des-brumes" and status["counts"]["created"] == len(hub.entries)
    # Un seul lot de relevé pour toute la séance, puis les deux résumés (lot 2) et les suggestions (lot 5).
    assert [r.response_schema["title"] for r in memory_requests(e)] == ["MemoryObservations", "GMSessionSummary",
                                                                         "PlayerRecap", "NextSessionIdeas"]


def test_a_second_pass_on_the_same_transcript_changes_nothing(tmp_path):
    e = env(tmp_path)
    sid = play(e, DEMO)
    link(e, sid)
    e.client.post(f"/api/v1/sessions/{sid}/close", headers=headers(e))
    e.drain()
    before = copy.deepcopy(e.hub.entries)
    report = e.client.portal.call(lambda: e.services.campaign_memory.run(sid, reason="manual", final=True))
    assert report["outcome"] == "unchanged" and report["batches"] == 0 and e.hub.entries == before


# ---------- §13 / MC-6 : une entrée corrigée par le MJ n'est pas réécrite par l'IA ----------
def test_an_entry_corrected_by_the_gm_is_never_rewritten(tmp_path):
    e = env(tmp_path)
    sid = play(e, DEMO[:1])
    link(e, sid)
    e.client.post(f"/api/v1/sessions/{sid}/memory/scene-end", headers=headers(e), json={"scene_ref": "scene/quai"})
    e.drain()
    key = entry_key("npc", ref="npc/maelle")
    assert e.hub.entries[key]["attitude"] == "friendly" and e.hub.entries[key]["scene_ref"] == "codex:scene/quai"  # MC-2
    e.hub.correct(key, title="Maëlle, espionne du culte", attitude="hostile")
    corrected = copy.deepcopy(e.hub.entries[key])
    e.services.memory.append(sid, "player", "Elarion: Merci encore Maëlle, tu es une amie.", visibility="all")
    report = e.client.portal.call(lambda: e.services.campaign_memory.run(sid, reason="manual"))
    assert report["counts"].get("protected") == 1 and report["outcome"] == "unchanged"
    entry = e.hub.entries[key]
    assert {k: entry[k] for k in ("title", "attitude", "version", "gm_corrected")} == \
        {k: corrected[k] for k in ("title", "attitude", "version", "gm_corrected")}
    assert entry["ai_pending"] == {"title": "Maëlle", "attitude": "friendly"}  # écarts seulement, gardés pour le MJ
    # Le modèle reçoit la correction comme vérité du MJ, à ne pas contredire.
    known = memory_requests(e)[-1].messages[-1].content
    assert '"title": "Maëlle, espionne du culte"' in known and '"gm_corrected": true' in known


# ---------- CDC §7 : IA de mémoire indisponible → la séance continue, rattrapage plus tard ----------
def test_memory_unavailable_never_blocks_and_is_caught_up_later(tmp_path):
    e = env(tmp_path)
    sid = play(e, DEMO)
    link(e, sid)
    e.hub.down = True
    r = e.client.post(f"/api/v1/sessions/{sid}/memory/scene-end", headers=headers(e), json={})
    assert r.status_code == 202 and r.json()["scheduled"]
    e.drain()
    status = e.services.campaign_memory.status(sid)
    assert status["last_outcome"] == "failed" and status["upto_seq"] == 0 and status["pending_messages"] >= len(DEMO)
    assert not e.hub.entries
    e.hub.down, e.hub.state = False, "closed"  # le hub revient ; la séance a été close côté hub entre-temps
    reports = e.client.portal.call(lambda: e.services.campaign_memory.catch_up(idle_s=3600))
    assert [r["outcome"] for r in reports] == ["recorded"] and reports[0]["final_done"]
    assert e.hub.by_kind("place_missed") and e.services.campaign_memory.status(sid)["pending_messages"] == 0
    assert e.client.portal.call(lambda: e.services.campaign_memory.catch_up(idle_s=0)) == []  # rien à refaire


def test_the_llm_failing_keeps_the_transcript_for_the_next_batch(tmp_path):
    e = env(tmp_path)
    sid = play(e, DEMO[:2])
    link(e, sid)

    async def broken(request):
        from rpg_gm_agents.errors import UpstreamUnavailable
        raise UpstreamUnavailable("down", reason="provider_down")
    e.provider.complete, original = broken, e.provider.complete
    report = e.client.portal.call(lambda: e.services.campaign_memory.run(sid, reason="manual"))
    assert report["outcome"] == "failed" and report["upto_seq"] == 0 and not e.hub.entries
    e.provider.complete = original
    report = e.client.portal.call(lambda: e.services.campaign_memory.run(sid, reason="manual"))
    assert report["outcome"] == "recorded" and set(e.hub.by_kind("place_visited")) == {"codex:location/quai",
                                                                                       "codex:location/phare"}


# ---------- CDC §7 coût : par lots pendant la partie, jamais à chaque message ----------
def test_during_play_the_memory_is_updated_by_batches(tmp_path):
    e = env(tmp_path, memory_batch_chars=1000)
    sid = play(e, DEMO[:1])
    link(e, sid)
    memory = e.services.campaign_memory
    assert not e.client.portal.call(lambda: _after_turn(memory, sid))  # moins de 1000 caractères en attente
    for index in range(12):
        e.services.memory.append(sid, "gm", f"La brume s'épaissit sur le quai, vague {index}, " + "lentement " * 8,
                                 visibility="all")
    assert e.client.portal.call(lambda: _after_turn(memory, sid))
    e.drain()
    assert len(memory_requests(e)) == 1 and memory.status(sid)["pending_messages"] == 0
    assert not e.client.portal.call(lambda: _after_turn(memory, sid))


async def _after_turn(memory, sid):
    return memory.after_turn(sid)


# ---------- §7 confidentialité : l'état du relevé est réservé au MJ ----------
def test_memory_routes_are_gm_only(tmp_path):
    e = env(tmp_path)
    sid = play(e, DEMO[:1])
    for method, path, body in (("get", "memory", None), ("post", "memory/scene-end", {})):
        r = getattr(e.client, method)(f"/api/v1/sessions/{sid}/{path}", headers=headers(e, "ana"),
                                      **({"json": body} if body is not None else {}))
        assert r.status_code in (403, 404), r.text
    bad = e.client.post(f"/api/v1/sessions/{sid}/memory/scene-end", headers=headers(e), json={"scene_ref": "x" * 201})
    assert bad.status_code == 422
    # La table ne connaît qu'un titre de scène : il sert de scène d'origine (texte libre du hub).
    titled = e.client.post(f"/api/v1/sessions/{sid}/memory/scene-end", headers=headers(e),
                           json={"scene_ref": "Le quai", "next_scene_ref": "  Le   phare "})
    assert titled.status_code == 202 and titled.json()["scene_ref"] == "Le quai"
    e.drain()
    assert e.services.campaign_memory.status(sid)["scene_ref"] == "Le phare"
    # Sans session du hub (aucune table liée), rien n'est écrit : le relevé attend.
    report = e.client.portal.call(lambda: e.services.campaign_memory.run(sid))
    assert report["outcome"] == "skipped" and report["error"] == "no_hub_session"
    # Seules des lectures : les limites (narration) et la mémoire (relecture du tour, garde-fous GF-17).
    assert not [tool for tool, _ in e.hub.calls if tool not in ("get_table_limits", "search_memory")]


# ---------- règles du code (clés stables, références du scénario seulement, lieux ratés) ----------
PLANNED = Planned("scenario/s", [{"id": "scene/a"}],
                  [{"id": "location/a", "name": "A", "order": 0, "scene_id": "codex:scene/a"},
                   {"id": "location/b", "name": "B", "order": 1, "scene_id": "codex:scene/b"},
                   {"id": "location/c", "name": "C", "order": 2, "scene_id": "codex:scene/c"}],
                  [{"id": "npc/x", "name": "X"}])


def test_records_keep_stable_keys_and_only_refs_of_the_scenario():
    out = records([Observation(kind="npc", ref="codex:npc/x", title="X", attitude="friendly", scene="scene/a"),
                   Observation(kind="npc", ref="npc/invented", title="Le Passeur Noir", attitude="hostile"),
                   Observation(kind="lead", title="Qui a éteint le phare ?", attitude="friendly"),
                   Observation(kind="place_visited", ref="npc/x", title="Chez X"),
                   Observation(kind="npc", ref="npc/x", title="X", attitude="hostile")], PLANNED, scene_ref=None, lang="fr")
    by_key = {r["key"]: r for r in out}
    assert set(by_key) == {"ai/npc/npc/x", "ai/npc/le-passeur-noir", "ai/lead/qui-a-eteint-le-phare", "ai/place_visited/chez-x"}
    assert by_key["ai/npc/npc/x"]["attitude"] == "hostile"  # deux observations de même clé : la dernière l'emporte
    assert by_key["ai/npc/le-passeur-noir"]["subject_ref"] is None  # identifiant inventé : jamais transmis
    assert by_key["ai/lead/qui-a-eteint-le-phare"]["attitude"] is None and by_key["ai/place_visited/chez-x"]["subject_ref"] is None


def test_missed_places_are_the_places_passed_by_and_close_once_visited():
    assert missed_places(PLANNED, set(), {}, lang="fr") == []
    first = missed_places(PLANNED, {"codex:location/c"}, {}, lang="fr")
    assert [(m["subject_ref"], m["status"]) for m in first] == [("codex:location/a", "open"), ("codex:location/b", "open")]
    known = {m["key"]: m for m in first}
    later = missed_places(PLANNED, {"codex:location/c", "codex:location/a"}, known, lang="fr")
    assert [(m["subject_ref"], m["status"]) for m in later] == [("codex:location/a", "closed"), ("codex:location/b", "open")]


def test_memory_settings():
    s = Settings.from_env({"LLM_PROVIDER": "openrouter", "MODEL_NARRATOR": "narr", "GM_AGENTS_ENV": "dev"})
    assert s.model_for("memory") == "narr" and s.memory_batch_chars == 6000 and s.memory_sweep_s == 120
    assert Settings.from_env({"LLM_PROVIDER": "fake", "GM_AGENTS_MEMORY_BATCH_CHARS": "0",
                              "GM_AGENTS_MEMORY_SWEEP_S": "0"}).memory_batch_chars == 0
    assert s.preparer_lang == "fr" and Settings.from_env({"LLM_PROVIDER": "fake",
                                                         "GM_AGENTS_PREPARER_LANG": "en"}).preparer_lang == "en"
    try:
        Settings.from_env({"LLM_PROVIDER": "fake", "GM_AGENTS_PREPARER_LANG": "de"})
    except ConfigError as exc:
        assert exc.reason == "bad_preparer_lang"
    else:
        raise AssertionError("GM_AGENTS_PREPARER_LANG=de")
    for bad in ({"GM_AGENTS_MEMORY_BATCH_CHARS": "10"}, {"GM_AGENTS_MEMORY_SWEEP_S": "1"},
                {"GM_AGENTS_MEMORY_MAX_EUR": "0"}, {"GM_AGENTS_MEMORY_MAX_TOKENS": "x"}):
        try:
            Settings.from_env({"LLM_PROVIDER": "fake", **bad})
        except ConfigError as exc:
            assert exc.reason == "bad_limits"
        else:
            raise AssertionError(bad)


def test_cursor_never_goes_back(tmp_path):
    e = env(tmp_path)
    sid = play(e, DEMO[:1])
    memory = e.services.campaign_memory
    memory._save(sid, upto_seq=5)
    memory._save(sid, upto_seq=3)
    with Session(e.services.engine) as db:
        assert db.get(CampaignMemoryCursor, sid).upto_seq == 5


# ---------- revue : demandes jamais perdues, origine conservée, rattrapage borné, dépense à part ----------
def test_a_request_made_during_a_pass_is_never_lost(tmp_path):
    e = env(tmp_path)
    sid = play(e, DEMO)
    link(e, sid)
    e.hub.state = "closed"
    memory = e.services.campaign_memory

    async def scenario():
        async with memory._locks.setdefault(sid, asyncio.Lock()):  # un rattrapage tient le verrou
            assert memory.session_end(sid) and memory.schedule(sid, "batch")
            assert len(memory._tasks) == 1  # une seule attente, demandes réunies
        await memory.drain()
    e.client.portal.call(scenario)
    status = memory.status(sid)
    assert status["final_done"] and status["pending_messages"] == 0 and e.hub.by_kind("place_missed")


def test_an_updated_entry_keeps_its_origin_session_and_scene(tmp_path):
    """MC-2 : un PNJ revu à la séance 2 reste « rencontré » à la séance 1, dans sa scène."""
    e = env(tmp_path)
    first = play(e, DEMO[:1])
    link(e, first)
    e.client.post(f"/api/v1/sessions/{first}/memory/scene-end", headers=headers(e), json={"scene_ref": "scene/quai"})
    e.drain()
    key = entry_key("npc", ref="npc/maelle")
    second, other = play(e, []), str(uuid.uuid4())
    e.hub.sessions.add(other)
    with Session(e.services.engine) as db:
        db.add(TableLink(session_id=second, table_session_id=other, campaign_ref=CAMP))
        db.commit()
    e.services.memory.append(second, "player", "Elarion: Maëlle, tu nous as trahis !", visibility="all")
    report = e.client.portal.call(lambda: e.services.campaign_memory.run(second, reason="manual"))
    entry = e.hub.entries[key]
    assert report["counts"].get("updated") and entry["attitude"] == "indifferent"  # l'attitude suit la partie
    assert entry["session_ref"] == "session/" + HUB_SESSION and entry["scene_ref"] == "codex:scene/quai"


def test_catch_up_gives_up_after_repeated_failures(tmp_path):
    e = env(tmp_path)
    sid = play(e, DEMO[:1])
    link(e, sid)
    e.hub.down = True
    memory = e.services.campaign_memory
    outcomes = [[r["outcome"] for r in e.client.portal.call(lambda: memory.catch_up(idle_s=0))] for _ in range(7)]
    assert outcomes == [["failed"]] * 5 + [[], []] and memory.status(sid)["failures"] == 5
    e.hub.down = False
    e.services.memory.append(sid, "player", "Elarion: Je salue Maëlle.", visibility="all")
    assert e.client.portal.call(lambda: memory.run(sid, reason="batch"))["outcome"] == "recorded"  # un tour relance
    assert memory.status(sid)["failures"] == 0


def test_memory_spending_never_eats_the_session_budget(tmp_path):
    from rpg_gm_agents.db import GameSession
    e = env(tmp_path)
    sid = play(e, DEMO)
    link(e, sid)
    with Session(e.services.engine) as db:
        before = db.get(GameSession, sid).spent_tokens
    e.client.portal.call(lambda: e.services.campaign_memory.run(sid, reason="manual"))
    with Session(e.services.engine) as db:
        assert db.get(GameSession, sid).spent_tokens == before
    assert e.services.campaign_memory.status(sid)["spent_tokens"] > 0  # suivie à part, visible du MJ


def test_planned_names_are_read_in_every_codex_shape():
    from rpg_gm_agents.campaign_memory import _label
    assert _label({"text": "Quai des Brumes", "content_lang": "fr"}, "fr") == "Quai des Brumes"  # vue localisée du codex
    assert _label({"fr": "Le quai", "en": "The quay"}, "en") == "The quay"  # nom bilingue
    assert _label({"fr": None, "en": "The quay"}, "fr") == "The quay"
    assert _label({"text": None, "content_lang": "fr"}, "fr") is None  # sans nom : l'identifiant servira
    assert _label("Le phare", "fr") == "Le phare" and _label("  ", "fr") is None
