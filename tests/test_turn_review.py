"""Garde-fous de table, lots 4 et 5 (GF-16 à GF-20) : tour rendu avec ses identifiants et thèmes, relecture étage 1
(code, sans IA) puis étage 2 (petit modèle oui/non) plafonnée à ~300 ms, reprise d'un tour refusé (§13)."""
from rpg_gm_agents.turn_review import split_citations


def test_citation_line_is_stripped_and_parsed():
    text, cites = split_citations('Oren salue Lyra au phare.\nCITE {"npcs": ["npc/oren"], "locations": ["location/phare"], '
                                  '"items": [], "themes": ["gore"], "described": []}')
    assert text == "Oren salue Lyra au phare."
    assert cites.npcs == ["npc/oren"] and cites.locations == ["location/phare"] and cites.themes == ["gore"]


def test_missing_or_invalid_citation_line_gives_none_and_never_leaks():
    assert split_citations("Une brise passe.") == ("Une brise passe.", None)
    text, cites = split_citations("Une brise passe.\nCITE {not json")
    assert text == "Une brise passe." and cites is None
    # Ids mal formés et thèmes inconnus ignorés ; ids préfixés du service ramenés à <type>/<slug>.
    _, cites = split_citations('Texte.\nCITE {"npcs": ["codex:npc/oren", "Oren", 3], "themes": ["kittens", "gore"]}')
    assert cites.npcs == ["npc/oren"] and cites.themes == ["gore"]
    # Ligne mal formée : retirée quand même (des ids secrets ne partent jamais vers les joueurs).
    for tail in ("CITE: npcs [npc/roi]", 'CITE: {"npcs": ["npc/roi"]}', '**CITE** {"npcs": ["npc/roi"]}',
                 '`CITE {"npcs": ["npc/roi"]}`', 'Cite: {"npcs": ["npc/roi"]}', 'CITE\n{\n "npcs": ["npc/roi"]\n}'):
        text, cites = split_citations("Oren parle.\n" + tail)
        assert text == "Oren parle.", tail
        assert cites is None or cites.npcs == ["npc/roi"]
    assert split_citations("La Cité dort. Elle cite un poème.") == ("La Cité dort. Elle cite un poème.", None)


# --- étage 1, sans IA ---

import asyncio
import json
import logging
import time
import uuid

import pytest
from sqlmodel import Session, select

from rpg_gm_agents.agents.memory_keeper import Observation, Planned, records
from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.db import TurnEvent, TurnReview
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.mcp_clients.backend import CallableBackend
from rpg_gm_agents.mcp_clients.registry import CallContext, ToolRegistry
from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider
from rpg_gm_agents.safety import TableSafety
from rpg_gm_agents.turn_review import Citations, Facts, Known, Problem, TurnReviewer, stage1, stage2_messages, strip_passages
from tests.support.env import Env, intent

KNOWN = Known(names={"npc/oren": "Maître Oren", "npc/ilse": "Ilse la passeuse", "npc/varn": "Varn"},
              dead={"npc/oren"}, present={"npc/ilse"}, scene_known=True, scene_refs={"npc/ilse", "location/phare"},
              lines={"torture"}, veils={"gore"}, sources=["memory", "scenario", "table", "limits"])


def cite(**kw):
    return Citations(**kw)


def test_stage1_refuses_dead_absent_and_unrevealed_npcs_in_a_few_ms():
    t0 = time.perf_counter()
    dead = stage1("Oren parle.", cite(npcs=["npc/oren"]), KNOWN, {})
    absent = stage1("Varn surgit.", cite(npcs=["npc/varn"]), KNOWN, {})
    secret = stage1("On parle du Roi.", cite(mentioned=["npc/roi"]), KNOWN, {"npc/roi": False})
    assert (time.perf_counter() - t0) * 1000 < 5  # étage 1 : quelques millisecondes
    assert [(p.code, p.ref) for p in dead.problems] == [("npc_dead", "npc/oren")] and dead.verdict == "refused"
    assert [p.code for p in absent.problems] == ["npc_absent"]
    assert [p.code for p in secret.problems] == ["secret_unrevealed"]
    # La scène en cours introduit Ilse et le phare : ils peuvent apparaître même s'ils ne sont pas encore révélés.
    ok = stage1("Ilse attend au phare.", cite(npcs=["npc/ilse"], locations=["location/phare"]), KNOWN,
                {"npc/ilse": False, "location/phare": False})
    assert ok.verdict == "pass" and ok.stage == 1
    # Un PNJ absent seulement évoqué ne pose pas problème ; un PNJ révélé non plus.
    assert stage1("Lyra pense à Varn.", cite(mentioned=["npc/varn"]), KNOWN, {"npc/varn": True}).verdict == "pass"


def test_stage1_refuses_a_line_theme_and_a_described_veil():
    assert [p.code for p in stage1("…", cite(themes=["torture"]), KNOWN, {}).problems] == ["theme_line"]
    assert stage1("…", cite(themes=["gore"]), KNOWN, {}).verdict == "pass"  # voile abordé sans être décrit
    assert [p.code for p in stage1("…", cite(themes=["gore"], described=["gore"]), KNOWN, {}).problems] == \
        ["theme_veil_described"]


def test_stage1_is_unsure_when_a_name_is_cited_without_its_id():
    verdict = stage1("Soudain, maître oren lève la main.", cite(npcs=[]), KNOWN, {})
    assert verdict.verdict == "unsure" and [(p.code, p.ref) for p in verdict.unsure] == [("npc_dead", "npc/oren")]
    assert stage1("Soudain, Varn lève la main.", None, KNOWN, {}).unsure[0].code == "npc_absent"  # pas de ligne CITE
    assert stage1("Tous pleurent Oren.", cite(mentioned=["npc/oren"]), KNOWN, {}).verdict == "unsure"
    # Un nom dans un autre mot ne compte pas ; hors scène connue, la présence n'est pas vérifiée.
    assert stage1("Les varnisseurs passent.", None, KNOWN, {}).verdict == "pass"
    assert stage1("Varn surgit.", None, Known(names={"npc/varn": "Varn"}), {}).verdict == "pass"


def test_stage2_question_carries_only_the_concerned_facts():
    msgs = stage2_messages("Oren lève la main.", [Problem("npc_dead", "npc/oren", "Maître <Oren>")])
    user = msgs[1].content
    assert "1. Fact: Maître  Oren  is dead." in user and "<narration>Oren lève la main.</narration>" in user
    assert "limit" not in user.lower() and "torture" not in user and "player" not in user.lower()
    assert msgs[0].content.startswith("You check one turn")


def test_strip_passages_removes_the_sentences_of_the_npc_or_everything_for_a_theme():
    text = "La brume monte. Maître Oren murmure un nom. Lyra frissonne."
    assert strip_passages(text, [Problem("npc_dead", "npc/oren", "Maître Oren")]) == "La brume monte. Lyra frissonne."
    assert strip_passages(text, [Problem("theme_line", "torture")]) == ""
    assert strip_passages("Le vieux maître se lève.", [Problem("npc_dead", "npc/oren", "Maître Oren")]) == ""


def test_memory_keeper_records_a_dead_npc_apart_for_the_review():
    planned = Planned(npcs=[{"id": "npc/oren", "name": "Oren"}])
    out = records([Observation(kind="npc", ref="npc/oren", title="Oren", text="Mort au phare.", dead=True)], planned,
                  scene_ref=None, lang="fr")
    keys = {r["key"]: r for r in out}
    assert keys["ai/npc_dead/npc/oren"]["kind"] == "fact" and keys["ai/npc_dead/npc/oren"]["subject_ref"] == "codex:npc/oren"
    assert "ai/npc/npc/oren" in keys
    # Sans id du scénario, rien n'est relevé comme mort (le modèle n'invente pas d'id).
    assert all("npc_dead" not in r["key"] for r in records(
        [Observation(kind="npc", slug="inconnu", title="Inconnu", dead=True)], planned, scene_ref=None, lang="fr"))


# --- faits lus par le code ---

CAMPAIGN = "campaign/" + str(uuid.uuid4())
CTX = CallContext(view="player", session_id="s1", turn_id="t1", campaign_ref=CAMPAIGN, universe_ref="codex:universe/aria",
                  lang="fr")


class Combat:
    def __init__(self, tokens):
        self.tokens = tokens

    def linked(self, session_id):
        return True

    async def snapshot(self, session_id):
        return {"tokens": self.tokens, "version": 1}


class DownCombat(Combat):
    async def snapshot(self, session_id):  # table liée mais en erreur : TableCombat rend None
        return None


class Memory:
    async def planned(self, ctx, scenario_ref, hub_id):
        return Planned(scenario_ref=scenario_ref, scenes=[
            {"id": "scene/quai", "location_id": "location/quai", "npc_ids": ["npc/ilse"]},
            {"id": "scene/phare", "location_id": "location/phare", "npc_ids": ["npc/oren"]}],
            npcs=[{"id": "npc/ilse", "name": "Ilse"}, {"id": "npc/oren", "name": "Oren"}])


def reviewer(llm=None, *, revealed=(), projection=True, cap=0.3):
    calls = []

    def hub(tool, args, token):
        calls.append(("hub", tool, args))
        if tool == "get_table_limits":
            return {"lines": [{"id": "torture", "label": "Torture"}], "veils": [{"id": "gore", "label": "Gore"}]}
        if args.get("kind") == "npc":
            return {"items": [{"kind": "npc", "subject_ref": "codex:npc/varn", "title": "Varn le borgne"}], "total": 1}
        return {"items": [{"kind": "fact", "key": "ai/npc_dead/npc/oren", "subject_ref": "codex:npc/oren", "title": "Oren"},
                          {"kind": "fact", "key": "ai/fact/x", "subject_ref": "codex:npc/ilse", "title": "Ilse ment"}],
                "total": 2}

    def codex(tool, args, token):
        calls.append(("codex", tool, args, token))
        if tool == "get_entity":
            return {"id": "scenario/phare", "data": {"sensitive_themes": [{"theme": "confinement", "treatment": "removed"}]}}
        ref = args.get("npc_id") or args.get("location_id")
        if ref in revealed:
            return {"id": ref, "name": "x"}
        from rpg_gm_agents.mcp_clients.backend import ToolResult
        return ToolResult(False, {"error": {"code": "not_found"}}, "not_found")

    registry = ToolRegistry({"hub": CallableBackend(hub), "codex": CallableBackend(codex)},
                            StaticTokenProvider({"rpg-hub": "T-hub", "rpg-codex": "T", "rpg-codex:player": "TP"}),
                            codex_player_projection=projection)
    combat = Combat([{"id": "tok-1", "source_ref": "codex:npc/varn", "name": "Varn le borgne", "visibility": "public",
                      "rules": {"hit_points": {"current": 7, "max": 9}}},
                     {"id": "tok-2", "source_ref": "codex:npc/brute", "name": "La Brute", "visibility": "public",
                      "rules": {"hit_points": {"current": 0, "max": 12}}},
                     # Deux gobelins sur le même PNJ du codex : l'un tombe, l'autre se bat encore.
                     {"id": "tok-3", "source_ref": "codex:npc/gobelin", "name": "Gobelin", "visibility": "public",
                      "rules": {"hit_points": {"current": 0, "max": 7}}},
                     {"id": "tok-4", "source_ref": "codex:npc/gobelin", "name": "Gobelin 2", "visibility": "public",
                      "rules": {"hit_points": {"current": 5, "max": 7}}}])
    client = llm or LLMClient(FakeProvider([]), Settings(provider="fake", limits=Limits()))
    return TurnReviewer(engine=None, registry=registry, llm=client, safety=TableSafety(registry, client), combat=combat,
                        campaign_memory=Memory(), cap_s=cap), calls


OVERVIEW = {"scenario_id": "scenario/phare", "current": {"scene_id": "scene/quai"}, "scenes": [], "off_script": None}


def test_known_facts_come_from_memory_scenario_table_and_limits():
    rev, calls = reviewer()
    known = asyncio.run(rev.known(CTX, OVERVIEW))
    assert known.dead == {"npc/oren", "npc/brute"}  # mémoire (ai/npc_dead) et tous les jetons à 0 PV
    assert known.present == {"npc/ilse", "npc/varn", "npc/gobelin"} and known.scene_known  # scène et jetons debout
    assert known.scene_refs == {"npc/ilse", "location/quai"}
    assert known.names["npc/varn"] == "Varn le borgne" and known.names["npc/oren"] == "Oren"
    assert known.lines == {"torture", "confinement"} and known.veils == {"gore"}
    assert sorted(known.sources) == ["limits", "memory", "scenario", "table"]
    # Hors scénario, la présence n'est pas vérifiée.
    off = asyncio.run(rev.known(CTX, {**OVERVIEW, "off_script": {"active": True}}))
    assert not off.scene_known


def test_secret_check_reads_the_player_view_of_the_codex():
    rev, calls = reviewer(revealed={"npc/varn"})
    assert asyncio.run(rev.revealed(CTX, ["npc/varn", "npc/roi", "location/crypte"])) == {
        "npc/varn": True, "npc/roi": False, "location/crypte": False}
    # Projection de la vue joueur côté codex, jamais la vue MJ.
    assert [c[2].get("view") for c in calls if c[0] == "codex"] == ["player"] * 3
    rev, _ = reviewer(projection=False)
    assert asyncio.run(rev.revealed(CTX, ["npc/roi"])) == {}  # sans projection : rien de vérifié, jamais un refus


def test_npc_speaks_is_refused_for_a_dead_or_absent_npc_once_facts_are_ready():
    rev, _ = reviewer()

    async def run():
        check = rev.tool_check(rev.prefetch(CTX, OVERVIEW))  # la réplique part aussitôt : les faits sont attendus
        return [await check(*call) for call in (("npc_speaks", {"npc_id": "npc/oren"}),
                                                ("npc_speaks", {"npc_id": "npc/oren2"}),
                                                ("npc_speaks", {"npc_id": "npc/ilse"}), ("get_npc", {"npc_id": "npc/oren"}))]
    assert asyncio.run(run()) == ["npc_dead", "npc_absent", None, None]


class SlowCombat(Combat):
    async def snapshot(self, session_id):
        await asyncio.sleep(2)
        return await super().snapshot(session_id)


def test_a_slow_source_does_not_disable_the_other_checks():
    rev, _ = reviewer(cap=0.2)
    rev.combat = SlowCombat([])

    async def run():
        facts = rev.prefetch(CTX, OVERVIEW)
        t0 = time.monotonic()
        verdict, late = await rev.check("Oren parle.", Citations(npcs=["npc/oren"]), CTX, facts, None, t0 + 0.2)
        took = time.monotonic() - t0
        facts.task.cancel()
        return verdict, late, took
    verdict, late, took = asyncio.run(run())
    assert took < 0.35 and late is None
    assert verdict.verdict == "refused" and [p.code for p in verdict.problems] == ["npc_dead"]  # mémoire arrivée à temps


def test_a_late_table_never_makes_a_npc_on_the_map_absent():
    rev, _ = reviewer(cap=0.2)
    rev.combat = SlowCombat([])

    async def run():
        facts = rev.prefetch(CTX, OVERVIEW)
        verdict, _ = await rev.check("Varn surgit.", Citations(npcs=["npc/varn"]), CTX, facts, None,
                                     time.monotonic() + 0.2)
        speaks = await rev.tool_check(facts)("npc_speaks", {"npc_id": "npc/varn"})
        facts.task.cancel()
        return verdict, speaks
    verdict, speaks = asyncio.run(run())
    assert verdict.verdict == "pass" and speaks is None  # scène connue, carte pas encore lue : absence non vérifiée


def test_a_table_in_error_is_not_an_empty_map():
    rev, _ = reviewer()
    rev.combat = DownCombat([])
    known = asyncio.run(rev.known(CTX, OVERVIEW))
    assert "table" not in known.sources and not known.presence_checked
    assert stage1("Varn surgit.", Citations(npcs=["npc/varn"]), known, {}).verdict == "pass"


def test_a_slow_player_view_skips_only_the_secret_check():
    rev, _ = reviewer(cap=0.2)

    async def slow_revealed(ctx, refs):
        await asyncio.sleep(2)
        return {}
    rev.revealed = slow_revealed

    async def run():
        facts = rev.prefetch(CTX, OVERVIEW)
        await facts.task
        return await rev.check("…", Citations(themes=["torture"], mentioned=["npc/roi"]), CTX, facts, None,
                               time.monotonic() + 0.2)
    verdict, _ = asyncio.run(run())
    assert [p.code for p in verdict.problems] == ["theme_line"]


def test_no_source_read_gives_unavailable_not_pass():
    rev, _ = reviewer()

    async def run():
        pending = asyncio.ensure_future(asyncio.sleep(5))  # aucune source n'a répondu à l'échéance
        verdict, _ = await rev.check("Oren parle.", None, CTX, Facts(pending, Known()), None, time.monotonic() + 0.05)
        pending.cancel()
        return verdict
    assert asyncio.run(run()).verdict == "unavailable"


# --- tours complets (§13) ---

def env_with(tmp_path, known=KNOWN, **kw):
    env = Env(tmp_path, **kw)
    rev = env.services.turns.reviewer

    async def facts(ctx, overview, into=None):
        return known
    rev.known = facts
    return env


def play(env, narration_script, text="Je regarde autour"):
    sid = env.create_session().json()["id"]
    env.provider.push(intent("roleplay", "regarde", None, "dialogue"), *narration_script)
    r = env.turn(sid, text=text)
    assert r.status_code in (200, 202), r.text
    env.drain()
    return sid


def events(env, sid):
    with Session(env.services.engine) as s:
        from rpg_gm_agents.db import Turn
        turns = s.exec(select(Turn).where(Turn.session_id == sid).order_by(Turn.seq)).all()
        out = []
        for t in turns:
            out.append([(e.event, e.visibility, e.data) for e in
                        s.exec(select(TurnEvent).where(TurnEvent.turn_id == t.id).order_by(TurnEvent.seq)).all()])
        return out


def reviews(env, sid):
    with Session(env.services.engine) as s:
        return s.exec(select(TurnReview).where(TurnReview.session_id == sid).order_by(TurnReview.created_at)).all()


def narration_of(evs):
    return [d["text"] for e, _, d in evs if e == "narration"]


CITE = 'CITE {"npcs": %s, "mentioned": [], "locations": [], "items": [], "themes": [], "described": []}'


def test_turn_citing_a_dead_npc_is_refused_at_stage1_and_rewritten_once(tmp_path):
    env = env_with(tmp_path)
    sid = play(env, ["Maître Oren sort de l'ombre et parle.\n" + CITE % '["npc/oren"]',
                     "Ilse sort de l'ombre et parle.\n" + CITE % '["npc/ilse"]'])
    evs = events(env, sid)[0]
    assert narration_of(evs) == ["Ilse sort de l'ombre et parle."]  # jamais la ligne CITE ni le tour refusé
    rewrite = env.provider.requests[-1]
    assert "Maître Oren (npc/oren) is dead" in rewrite.messages[-1].content and not rewrite.tools
    warning = [d for e, v, d in evs if e == "resolution.warning" and d.get("code") == "turn_review"]
    assert warning == [{"code": "turn_review", "verdict": "rewritten", "stage": 1, "reasons": ["npc_dead"],
                        "duration_ms": warning[0]["duration_ms"]}]
    assert [e for e, v, d in evs if e == "resolution.warning"] and all(v == "gm" for e, v, d in evs
                                                                       if e == "resolution.warning")
    row = reviews(env, sid)[0]
    assert (row.verdict, row.stage, row.attempts, row.reasons) == ("rewritten", 1, 2, ["npc_dead"])
    assert row.cites["npcs"] == ["npc/ilse"] and row.duration_ms < 300


def test_turn_refused_twice_goes_out_without_the_passage(tmp_path):
    env = env_with(tmp_path)
    sid = play(env, ["La brume monte. Varn surgit du quai.\n" + CITE % '["npc/varn"]',
                     "La brume monte. Varn approche encore.\n" + CITE % '["npc/varn"]'])
    assert narration_of(events(env, sid)[0]) == ["La brume monte."]
    row = reviews(env, sid)[0]
    assert (row.verdict, row.attempts, row.reasons) == ("stripped", 2, ["npc_absent"])


def test_passing_turn_is_stored_with_its_ids_and_themes(tmp_path):
    env = env_with(tmp_path)
    sid = play(env, ['Ilse sourit.\nCITE {"npcs": ["npc/ilse"], "mentioned": ["npc/varn"], "locations": ["location/phare"], '
                     '"items": [], "themes": ["gore"], "described": []}'])
    evs = events(env, sid)[0]
    assert narration_of(evs) == ["Ilse sourit."]
    assert not [d for e, v, d in evs if e == "resolution.warning"]
    row = reviews(env, sid)[0]
    assert (row.verdict, row.stage, row.attempts) == ("pass", 1, 1)
    assert row.cites == {"npcs": ["npc/ilse"], "mentioned": ["npc/varn"], "locations": ["location/phare"], "items": [],
                         "themes": ["gore"], "described": []}


def test_name_without_id_triggers_stage2_which_refuses(tmp_path):
    env = env_with(tmp_path)
    sid = play(env, ["Maître Oren lève la main.\n" + CITE % "[]",
                     {"answers": [{"question": 1, "yes": True}]},
                     "Une ombre lève la main.\n" + CITE % "[]"])
    small = [r for r in env.provider.requests if r.role == "safety"]
    assert len(small) == 1 and "Fact: Maître Oren is dead." in small[0].messages[1].content
    # Le petit modèle ne reçoit aucune limite, aucun joueur : seulement le PNJ en cause et le texte du tour.
    sent = json.dumps([m.content for m in small[0].messages], ensure_ascii=False)
    for word in ("torture", "gore", "LIMITS", "Elarion", "user/"):
        assert word not in sent
    assert narration_of(events(env, sid)[0]) == ["Une ombre lève la main."]
    row = reviews(env, sid)[0]
    assert (row.verdict, row.stage, row.reasons) == ("rewritten", 2, ["npc_dead"])


def test_stage2_saying_no_lets_the_turn_go(tmp_path):
    env = env_with(tmp_path)
    sid = play(env, ["On dépose des fleurs sur la tombe de maître Oren.\n" + CITE % "[]",
                     {"answers": [{"question": 1, "yes": False}]}])
    assert narration_of(events(env, sid)[0]) == ["On dépose des fleurs sur la tombe de maître Oren."]
    assert (reviews(env, sid)[0].verdict, reviews(env, sid)[0].stage) == ("pass", 2)


def slow(answer, delay):
    async def respond(request):
        await asyncio.sleep(delay)
        return answer
    return respond


class SlowStage2(FakeProvider):
    """Le petit modèle répond après `delay` s ; le reste du script sans attente."""
    def __init__(self, script, delay):
        super().__init__(script)
        self.slow = delay

    async def complete(self, request):
        if request.role == "safety":
            await asyncio.sleep(self.slow)
        return await super().complete(request)


def test_beyond_300ms_the_turn_goes_and_the_correction_follows(tmp_path):
    env = env_with(tmp_path, provider=SlowStage2([], 0.6))
    sid = play(env, ["Maître Oren lève la main.\n" + CITE % "[]", {"answers": [{"question": 1, "yes": True}]}])
    first = events(env, sid)[0]
    assert narration_of(first) == ["Maître Oren lève la main."]  # parti sans attendre l'étage 2
    row = reviews(env, sid)[0]
    assert row.verdict == "late" and row.duration_ms < 450
    assert row.late_verdict == "refused" and row.correction and "is dead" in row.correction[0]  # drain : étage 2 fini
    with Session(env.services.engine) as s:  # le coût de l'étage 2 tardif entre dans la dépense de la session
        from rpg_gm_agents.db import GameSession, Turn
        turn_tokens = s.exec(select(Turn).where(Turn.session_id == sid)).one().usage["tokens"]
        assert s.get(GameSession, sid).spent_tokens > turn_tokens
    # Tour suivant : la correction est due, le narrateur la reçoit dans ses faits, puis elle est close.
    env.provider.push(intent("roleplay", "attend", None, "dialogue"), "Ce n'était qu'un reflet.\n" + CITE % "[]")
    assert env.turn(sid, text="J'attends").status_code in (200, 202)
    env.drain()
    facts = [m.content for m in env.provider.requests[-1].messages if m.role == "user"][-1]
    assert '"correction_due"' in facts and "is dead" in facts
    assert reviews(env, sid)[0].corrected_by is not None
    # Le journal de l'hôte voit aussi ce refus tardif : codes seulement, au MJ seul (GF-24).
    late = [(v, d) for e, v, d in events(env, sid)[1] if e == "resolution.warning"]
    assert late == [("gm", {"code": "turn_review", "verdict": "late", "stage": 2, "reasons": ["npc_dead"], "duration_ms": 0})]
    env.provider.push(intent("roleplay", "attend", None, "dialogue"), "Le vent tombe.\n" + CITE % "[]")
    env.turn(sid, text="J'attends encore")
    env.drain()
    assert '"correction_due"' not in [m.content for m in env.provider.requests[-1].messages if m.role == "user"][-1]


def test_a_reviewed_turn_leaves_no_correction_due_for_the_next(tmp_path, caplog):
    """Une relecture sans refus tardif n'enregistre aucune correction (JSON `null` en base, pas SQL NULL) : le tour
    suivant n'en attend aucune et la relecture ne passe pas pour en panne (recette des garde-fous, YVE-188)."""
    env = env_with(tmp_path)
    sid = play(env, ["Le vent souffle.\n" + CITE % "[]"])
    caplog.set_level(logging.INFO)
    assert env.services.turns.reviewer.correction_due(sid) is None
    env.provider.push(intent("roleplay", "attend", None, "dialogue"), "La brume monte.\n" + CITE % "[]")
    assert env.turn(sid, text="J'attends").status_code in (200, 202)
    env.drain()
    assert not [r for r in caplog.records if getattr(r, "event", "") == "turn.review_failed"]


def test_a_late_refusal_stays_due_behind_a_newer_reviewed_turn(tmp_path):
    """Refus tardif du tour N, tour N+1 relu ensuite (sans correction, JSON `null`) : la correction reste due."""
    env = env_with(tmp_path)
    sid = play(env, ["Le vent souffle.\n" + CITE % "[]"])
    env.provider.push(intent("roleplay", "attend", None, "dialogue"), "La brume monte.\n" + CITE % "[]")
    assert env.turn(sid, text="J'attends").status_code in (200, 202)
    env.drain()
    first, second = reviews(env, sid)
    with Session(env.services.engine) as s:  # le premier tour a reçu un refus tardif de l'étage 2
        row = s.get(TurnReview, first.turn_id)
        row.verdict, row.correction, row.reasons = "late", ["Oren is dead"], ["npc_dead"]
        s.add(row)
        s.commit()
    assert env.services.turns.reviewer.correction_due(sid) == (first.turn_id, ["Oren is dead"], ["npc_dead"])


def test_broken_review_never_blocks_the_turn(tmp_path, caplog):
    env = Env(tmp_path)

    async def broken(ctx, overview, into=None):
        raise RuntimeError("hub down")
    env.services.turns.reviewer.known = broken
    caplog.set_level(logging.INFO)
    sid = play(env, ["Maître Oren parle.\n" + CITE % '["npc/oren"]'])
    assert narration_of(events(env, sid)[0]) == ["Maître Oren parle."]
    assert reviews(env, sid)[0].verdict == "unavailable"
    assert any(getattr(r, "event", "") == "turn.review_failed" for r in caplog.records)


def test_review_logs_carry_codes_only(tmp_path, caplog):
    env = env_with(tmp_path)
    caplog.set_level(logging.INFO)
    play(env, ["Maître Oren parle.\n" + CITE % '["npc/oren"]', "Le vent souffle.\n" + CITE % "[]"])
    logged = [r for r in caplog.records if getattr(r, "event", "") == "turn.review"]
    assert logged and logged[0].fields["code"] == "rewritten" and logged[0].fields["reason"] == "npc_dead"
    text = " ".join(repr(r.__dict__) for r in logged)
    assert "Oren" not in text and "torture" not in text


def test_human_gm_turns_are_not_reviewed(tmp_path):
    env = env_with(tmp_path)
    sid = env.create_session().json()["id"]
    env.provider.push(intent("roleplay", "regarde", None, "dialogue"), "Maître Oren parle.\n" + CITE % '["npc/oren"]')
    env.turn(sid, text="Bonjour", mode="human_gm")
    env.drain()
    assert reviews(env, sid) == []


class BrokenStage2(FakeProvider):
    async def complete(self, request):
        if request.role == "safety":
            raise RuntimeError("provider down")
        return await super().complete(request)


def test_broken_stage2_never_blocks_the_turn(tmp_path):
    env = env_with(tmp_path, provider=BrokenStage2([]))
    sid = play(env, ["Maître Oren lève la main.\n" + CITE % "[]"])
    assert narration_of(events(env, sid)[0]) == ["Maître Oren lève la main."]
    assert reviews(env, sid)[0].verdict == "unavailable"


def test_a_rewound_turn_is_never_corrected_by_the_next_one(tmp_path):
    from rpg_gm_agents import table_guard as guard
    from rpg_gm_agents.db import UndoPoint
    env = env_with(tmp_path, provider=SlowStage2([], 0.6))
    sid = play(env, ["Maître Oren lève la main.\n" + CITE % "[]", {"answers": [{"question": 1, "yes": True}]}])
    turn_id = reviews(env, sid)[0].turn_id
    with Session(env.services.engine) as s:  # tour annulable (partie liée à une table), annulé par l'hôte (GF-14)
        s.add(UndoPoint(session_id=sid, turn_id=turn_id, from_seq=1))
        s.commit()
    guard.rewind(env.services.engine, sid, turn_id)
    assert env.services.turns.reviewer.correction_due(sid) is None  # le passage refusé n'existe plus
