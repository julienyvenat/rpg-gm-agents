"""Jets cachés du MJ IA (CDC « Jets cachés », lot 5, IA-1 à IA-6) : outils, issue toujours narrée, jamais la difficulté."""
import asyncio
import json
import uuid

import pytest
from sqlmodel import Session

from rpg_gm_agents.agents.narrator import NarrationRequest, facts_for
from rpg_gm_agents.agents.models import Resolution
from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.db import GameSession, make_engine
from rpg_gm_agents.errors import GMError
from rpg_gm_agents.hidden_rolls import HiddenRollTable, cites_difficulty, register_hidden_roll_tools, scrub
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.llm.reactive import ReactiveFakeProvider
from rpg_gm_agents.mcp_clients.registry import CallContext
from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider
from rpg_gm_agents.services import build_services
from rpg_gm_agents.table_dice import TableDice, TableLink
from rpg_gm_agents.testing.hidden_table import TABLE, FakeHiddenTable
from rpg_gm_agents.testing.world import World, calls
from tests.test_table_mode import Tokens

DC_TABLE = "rules:section/playing-the-game/d20-tests/ability-checks"
READ_DC = ("get_section", {"section_id": "playing-the-game/d20-tests/ability-checks"})


def linked(backend):
    engine = make_engine("sqlite://")
    tokens = Tokens()
    table = TableDice(engine, Settings(env="dev", provider="scripted"), tokens, backend=backend)
    with Session(engine) as db:
        db.add(GameSession(id="gm-session", campaign_ref="campaign/x", universe_ref="codex:universe/x", edition_id="e",
                           owner_sub="user/gm"))
        db.flush()
        db.add(TableLink(session_id="gm-session", table_session_id=TABLE, campaign_ref="campaign/x"))
        db.commit()
    return table, tokens


@pytest.fixture
def setup():
    world = World()
    pcs = [world.characters.add_pc(name=name) for name in ("Lyra", "Bram", "Cael")]
    backend = FakeHiddenTable(dice=[14, 4, 12])
    table, tokens = linked(backend)
    register_hidden_roll_tools(world.registry, table)
    ctx = CallContext(view="player", session_id="gm-session", turn_id="turn-1", lang="fr", character_ids=frozenset(pcs),
                      edition_id="dnd5e-srd-5.2.1", campaign_ref=world.campaign_ref)
    return world, backend, tokens, pcs, ctx


def call(world, name, args, ctx, role="arbiter"):
    return asyncio.run(world.registry.call(role, name, args, ctx))


def test_difficulty_needs_a_rule_read_this_turn_and_cited(setup):
    """IA-1: the AI GM sets a hidden difficulty from the rules it actually read, and cites it."""
    world, backend, tokens, pcs, ctx = setup
    body = {"kind": "requested", "expression": "1d20+3", "label": "Perception", "character_id": pcs[0], "difficulty": 15}
    with pytest.raises(GMError) as error:
        call(world, "hidden_roll", body, ctx)
    assert error.value.reason == "rule_citation_required"
    with pytest.raises(GMError) as error:
        call(world, "hidden_roll", body | {"rule_ref": DC_TABLE}, ctx)
    assert error.value.reason == "rule_not_read"
    with pytest.raises(GMError) as error:
        call(world, "hidden_roll", {"kind": "requested", "expression": "1d20", "label": "x", "character_id": pcs[0]}, ctx)
    assert error.value.reason == "difficulty_required"
    assert call(world, *READ_DC, ctx).ok and DC_TABLE in ctx.rules_read
    made = call(world, "hidden_roll", body | {"rule_ref": DC_TABLE, "reason": "Un fil tendu barre le couloir"}, ctx)
    assert made.ok and made.data["status"] == "requested" and made.data["character_id"] == pcs[0]
    shown = {k: v for k, v in made.data.items() if k != "next"}
    plain = json.dumps({k: v for k, v in shown.items() if not k.endswith("_id")})  # ids are random uuids
    assert "difficulty" not in json.dumps(shown) and "15" not in plain
    sent = [args for tool, args in backend.calls if tool == "hidden_roll"][0]
    assert sent["target"] == "characters:character/" + pcs[0] and sent["difficulty"] == 15 and sent["rule_ref"] == DC_TABLE
    assert sent["session_id"] == TABLE and sent["lang"] == "fr" and ("rpg-table", ("table:state", "table:write"), "gm") in tokens.requests
    # Same turn, same request: the same operation, never a second die.
    again = call(world, "hidden_roll", body | {"rule_ref": DC_TABLE, "reason": "Un fil tendu barre le couloir"}, ctx)
    assert again.data["hidden_roll_id"] == made.data["hidden_roll_id"] and len(backend.order) == 1


def test_secret_roll_outcome_is_known_and_noted_for_narration(setup):
    world, backend, _, pcs, ctx = setup
    call(world, *READ_DC, ctx)
    made = call(world, "hidden_roll", {"kind": "secret", "expression": "1d20+2", "label": "Discrétion du gobelin",
                                       "difficulty": 12, "rule_ref": DC_TABLE, "reason": "Le gobelin se cache"}, ctx).data
    assert made["status"] == "rolled" and made["total"] == 16 and made["outcome"] == "success"
    assert "Outcome known" in made["next"] and ctx.hidden_rolls == [made["hidden_roll_id"]]
    # A secret roll without a difficulty needs no rule (e.g. a reaction table); a secret roll has no target.
    assert call(world, "hidden_roll", {"kind": "secret", "expression": "1d6", "label": "Réaction"}, ctx).ok
    with pytest.raises(GMError):
        call(world, "hidden_roll", {"kind": "secret", "expression": "1d6", "label": "x", "character_id": pcs[0]}, ctx)


def test_group_roll_members_and_validation(setup):
    """IA-6: the AI GM asks a group roll; each member keeps the expression of its own sheet."""
    world, backend, _, pcs, ctx = setup
    call(world, *READ_DC, ctx)
    base = {"kind": "group", "expression": "1d20", "label": "Discrétion", "difficulty": 15, "rule_ref": DC_TABLE}
    for members in ([{"character_id": pcs[0]}], [{"character_id": pcs[0]}, {"character_id": pcs[0]}],
                    [{"character_id": pcs[0]}, {"character_id": str(uuid.uuid4())}]):
        try:
            assert not call(world, "hidden_roll", base | {"members": members}, ctx).ok  # schema: two members at least
        except GMError as error:
            assert error.reason in ("invalid_group", "unknown_character")
    made = call(world, "hidden_roll", base | {"members": [{"character_id": pcs[0], "expression": "1d20+5"},
                                                          {"character_id": pcs[1]}, {"character_id": pcs[2], "expression": "1d20+1"}]}, ctx)
    assert made.ok and made.data["kind"] == "group" and [m["character_id"] for m in made.data["members"]] == pcs
    sent = [args for tool, args in backend.calls if tool == "hidden_roll"][-1]["members"]
    assert sent[0] == {"target": "characters:character/" + pcs[0], "expression": "1d20+5"} and "expression" not in sent[1]
    assert ctx.hidden_rolls == []  # the outcome is not known yet: the players roll first


def test_human_gm_consultation_and_unlinked_games(setup):
    world, backend, _, pcs, ctx = setup
    consult = CallContext(view="gm", session_id="gm-session", turn_id="c", character_ids=frozenset(pcs))
    for name, args in (("hidden_roll", {"kind": "secret", "expression": "1d20", "label": "x"}), ("list_hidden_rolls", {}),
                       ("manage_hidden_roll", {"hidden_roll_id": str(uuid.uuid4()), "action": "reveal"})):
        with pytest.raises(GMError) as error:
            call(world, name, args, consult)
        assert error.value.reason == "hidden_roll_not_allowed"
    offline = TableDice(make_engine("sqlite://"), Settings(env="dev", provider="fake"), Tokens())
    hidden = HiddenRollTable(offline)
    unlinked = CallContext(view="player", session_id="nowhere", turn_id="t", character_ids=frozenset(pcs))
    assert asyncio.run(hidden.create({"kind": "secret", "expression": "1d20", "label": "x"}, unlinked))["reason"] == "no_table_binding"
    assert asyncio.run(hidden.pending("nowhere", {}))["outcomes"] == []


def test_pending_outcomes_never_carry_the_difficulty_and_settle_resolves(setup):
    world, backend, _, pcs, ctx = setup
    call(world, *READ_DC, ctx)
    call(world, "hidden_roll", {"kind": "requested", "expression": "1d20+3", "label": "Perception", "character_id": pcs[0],
                                "difficulty": 15, "rule_ref": DC_TABLE, "reason": "Fil tendu"}, ctx)
    call(world, "hidden_roll", {"kind": "group", "expression": "1d20+1", "label": "Discrétion", "difficulty": 13, "rule_ref": DC_TABLE,
                                "members": [{"character_id": pcs[1]}, {"character_id": pcs[2]}]}, ctx)
    hidden = HiddenRollTable(linked(backend)[0])
    names = dict(zip(pcs, ("Lyra", "Bram", "Cael")))
    waiting = asyncio.run(hidden.pending("gm-session", names))
    assert waiting["outcomes"] == [] and {r["character"] for r in waiting["requests"]} == {"Lyra", "Bram", "Cael"}
    backend.players_roll()  # Lyra 14+3=17 ≥ 15; Bram 4+1=5, Cael 12+1=13 ≥ 13: one of two, at least half
    ready = asyncio.run(hidden.pending("gm-session", names))
    assert ready["requests"] == [] and len(ready["ids"]) == 2
    check, group = ready["outcomes"]
    assert check == {"kind": "check", "about": "Perception", "gm_outcome": "success", "gm_note": "Fil tendu", "character": "Lyra"}
    assert group["gm_outcome"] == "success" and group["members"] == [{"character": "Bram", "gm_outcome": "failure"},
                                                                    {"character": "Cael", "gm_outcome": "success"}]
    shown = json.dumps({key: value for key, value in ready.items() if key != "ids"})  # ids are random uuids
    assert "15" not in shown and "13" not in shown and "difficulty" not in shown
    done = asyncio.run(hidden.settle(ctx, ready["ids"]))
    assert done == ready["ids"]
    assert {r["status"] for r in backend.rolls.values()} == {"resolved"}
    # Already closed: a second settle is skipped quietly, never a failed turn.
    assert asyncio.run(hidden.settle(CallContext(view="player", session_id="gm-session", turn_id="turn-2"), ready["ids"])) == []


def test_reveal_and_cancel_tools(setup):
    """IA-5 reveal when the scenario calls for it; JC-8 a cancelled roll is redone at once."""
    world, backend, _, pcs, ctx = setup
    call(world, *READ_DC, ctx)
    made = call(world, "hidden_roll", {"kind": "secret", "expression": "1d20", "label": "Piège", "difficulty": 10, "rule_ref": DC_TABLE}, ctx).data
    cancelled = call(world, "manage_hidden_roll", {"hidden_roll_id": made["hidden_roll_id"], "action": "cancel", "reason": "Mauvais dé",
                                                   "expression": "1d20+2"}, ctx, "narrator").data
    assert cancelled["status"] == "cancelled" and cancelled["redo"]["status"] == "rolled"
    assert ctx.hidden_rolls == [made["hidden_roll_id"], cancelled["redo"]["hidden_roll_id"]]
    revealed = call(world, "manage_hidden_roll", {"hidden_roll_id": cancelled["redo"]["hidden_roll_id"], "action": "reveal"}, ctx).data
    assert revealed["status"] == "revealed"
    with pytest.raises(GMError):  # a corrected difficulty is cited like any other
        call(world, "manage_hidden_roll", {"hidden_roll_id": made["hidden_roll_id"], "action": "cancel", "difficulty": 12}, ctx)
    listed = call(world, "list_hidden_rolls", {}, ctx, "narrator").data["items"]
    assert [i["status"] for i in listed] == ["cancelled", "revealed"] and "difficulty" not in json.dumps(listed)


def test_difficulty_guard_and_scrub():
    for text in ("Le DD 15 était trop haut.", "DC 12 check", "une difficulté de 15", "difficulty: 20"):
        assert cites_difficulty(text), text
    for text in ("Lyra repère un fil tendu.", "Il y a 15 gardes.", "Le dédale est sombre."):
        assert not cites_difficulty(text), text
    assert scrub("Lyra avance. Le DD 15 la bloque. Elle recule.") == "Lyra avance. Elle recule."



def test_pending_still_sees_new_rolls_after_fifty_closed_ones(setup):
    """The table pages oldest first, 50 by default: the AI GM asks for every open roll plus the newest closed ones."""
    world, backend, _, pcs, ctx = setup
    backend.dice = [10] * 60
    hidden = HiddenRollTable(linked(backend)[0])
    for n in range(55):
        call(world, "hidden_roll", {"kind": "secret", "expression": "1d20", "label": f"n{n}"}, ctx)
    settled = 0
    while ids := asyncio.run(hidden.pending("gm-session", {}))["ids"]:  # at most MAX_FACTS outcomes per turn
        settled += len(asyncio.run(hidden.settle(ctx, ids)))
    assert settled == 55
    call(world, *READ_DC, ctx)
    call(world, "hidden_roll", {"kind": "requested", "expression": "1d20", "label": "Perception", "character_id": pcs[0],
                                "difficulty": 15, "rule_ref": DC_TABLE}, ctx)
    waiting = asyncio.run(hidden.pending("gm-session", {pcs[0]: "Lyra"}))
    assert [r["character"] for r in waiting["requests"]] == ["Lyra"]
    backend.players_roll()
    assert len(asyncio.run(hidden.pending("gm-session", {}))["ids"]) == 1
    assert any(args.get("recent") for tool, args in backend.calls if tool == "list_hidden_rolls")

def test_narrator_facts_carry_outcomes_and_scrub_the_arbiter_note():
    hidden = {"outcomes": [{"kind": "check", "about": "Perception", "gm_outcome": "failure", "gm_note": "x", "character": "Lyra"}],
              "requests": [{"character": "Bram", "about": "Athlétisme"}], "ids": ["a"]}
    req = NarrationRequest("Lyra", "je fouille", "action", Resolution("skill_check", True, None, "Perception DD 15 : 17, réussite"),
                           lang="fr", hidden=hidden)
    facts = facts_for(req)
    assert facts["hidden_outcomes"][0]["gm_outcome"] == "failure" and facts["hidden_requests"][0]["character"] == "Bram"
    assert "DD 15" not in json.dumps(facts, ensure_ascii=False)
    roleplay = facts_for(NarrationRequest("Lyra", "j'attends", "roleplay", lang="fr", hidden=hidden))
    assert roleplay["hidden_outcomes"] and "ids" not in roleplay


def services_with(script, backend, world, provider=None):
    settings = Settings(provider="fake", limits=Limits(200_000, 2_000_000, 5.0, 50.0))
    llm = LLMClient(provider or FakeProvider(script), settings)
    return build_services(settings=settings, llm=llm, offline_dice=True, engine=make_engine("sqlite://"),
                          backends={"rules": world.rules, "characters": world.chars, "codex": world.codex, "media": world.media,
                                    "table": backend},
                          tokens=StaticTokenProvider({a: "T" for a in ("rpg-rules", "rpg-characters", "rpg-media", "rpg-codex",
                                                                         "rpg-table")} | {"rpg-codex:player": "TP"}))


def play(svc, pcs, names, turns):
    from rpg_gm_agents.harness import play_script
    return asyncio.run(play_script({"turns": turns, "lang": "fr", "table_session_id": TABLE}, svc, pcs, names))


def narrations(transcript):
    return [e["data"]["text"] for t in transcript for e in t["events"] if e["event"] == "narration"]


def test_ai_gm_turns_always_narrate_the_outcome_without_the_difficulty():
    """Acceptance 5 (core): request → the player rolls → a triggered turn narrates the outcome, then closes it."""
    world = World()
    pcs = [world.characters.add_pc(name="Lyra")]
    backend = FakeHiddenTable(dice=[6])
    reactive = ReactiveFakeProvider()
    script = [{"intent": "action", "summary": "fouille le couloir", "target": None, "action_type": "skill_check"},
              calls(READ_DC, ("hidden_roll", {"kind": "requested", "expression": "1d20+3", "label": "Perception",
                                              "character_id": "{pc}", "difficulty": 15, "rule_ref": DC_TABLE,
                                              "reason": "Un fil tendu barre le couloir"})),
              "ok",
              {"action_type": "skill_check", "mechanical": False, "success": None, "summary": "Perception demandée (DD 15)",
               "roll_ids": [], "rule_refs": [], "effects": [], "refusal": None},
              lambda request: reactive._text_with_tools(request),
              lambda request: reactive._text_with_tools(request)]
    script[1]["tool_calls"][1]["arguments"]["character_id"] = pcs[0]
    svc = services_with(script, backend, world)
    transcript = play(svc, pcs, ["Lyra"], [{"text": "Je fouille le couloir.", "actor": 0},
                                           {"text": "Lyra lance les dés : Perception", "actor": 0, "trigger": "hidden_roll",
                                            "before": backend.players_roll}])
    first, second = narrations(transcript)
    assert "C'est au tour de Lyra de lancer les dés." in first
    assert "Lyra ne remarque rien d'inhabituel" in second  # 6+3 = 9 < 15, told in fiction
    for text in (first, second):
        assert not cites_difficulty(text) and "15" not in text and "échec" not in text and "réussite" not in text
    # The triggered turn skipped the router and the arbiter, and closed the narrated roll (reminder gone).
    intents = [e["data"]["intent"] for t in transcript for e in t["events"] if e["event"] == "intent"]
    assert intents == ["action", "roleplay"]
    narrated = [e["data"] for t in transcript for e in t["events"] if e["event"] == "hidden_roll.narrated"]
    assert len(narrated) == 1 and backend.rolls[next(iter(backend.rolls))]["status"] == "resolved"
    assert all(e["visibility"] == "gm" for t in transcript for e in t["events"] if e["event"] == "hidden_roll.narrated")


def test_narration_citing_the_difficulty_is_corrected_before_publication():
    world = World()
    pcs = [world.characters.add_pc(name="Lyra")]
    backend = FakeHiddenTable(dice=[18])
    script = [{"intent": "roleplay", "summary": "attend", "target": None, "action_type": "dialogue"},
              calls(READ_DC, ("hidden_roll", {"kind": "secret", "expression": "1d20", "label": "Discrétion du garde",
                                              "difficulty": 14, "rule_ref": DC_TABLE})),
              "Le garde passe sans un regard. Son jet de 18 bat le DD 14. Lyra reste immobile."]
    svc = services_with(script, backend, world)
    transcript = play(svc, pcs, ["Lyra"], [{"text": "J'attends dans l'ombre.", "actor": 0}])
    (text,) = narrations(transcript)
    assert text == "Le garde passe sans un regard. Lyra reste immobile."
    events = [e["event"] for e in transcript[0]["events"]]
    assert "narration.corrected" in events and "hidden_roll.narrated" in events
    assert next(iter(backend.rolls.values()))["status"] == "resolved"  # the narrator's own secret roll is closed too


def test_human_gm_mode_and_question_turns_leave_hidden_rolls_alone():
    world = World()
    pcs = [world.characters.add_pc(name="Lyra")]
    backend = FakeHiddenTable()
    backend._create({"kind": "secret", "expression": "1d20", "difficulty": 10, "label": "x", "lang": "fr"})
    svc = services_with([{"intent": "system", "summary": "?", "target": None, "action_type": "question"}, "Réponse."], backend, world)
    transcript = play(svc, pcs, ["Lyra"], [{"text": "Combien de PV me reste-t-il ?", "actor": 0}])
    assert not [e for e in transcript[0]["events"] if e["event"] == "hidden_roll.narrated"]
    assert next(iter(backend.rolls.values()))["status"] == "rolled"


def test_ai_gm_goes_on_without_an_absent_player(setup):
    """CDC §11: an absent player never blocks the group; the AI GM goes on and narrates the outcome."""
    world, backend, _, pcs, ctx = setup
    call(world, *READ_DC, ctx)
    made = call(world, "hidden_roll", {"kind": "group", "expression": "1d20+3", "label": "Discrétion", "difficulty": 15,
                                       "rule_ref": DC_TABLE, "members": [{"character_id": pcs[0]}, {"character_id": pcs[1]}]}, ctx).data
    first = backend.rolls["hidden-roll/" + made["members"][0]["hidden_roll_id"]]
    first["result"], first["status"], first["outcome"] = {"total": 17}, "rolled", "success"
    with pytest.raises(GMError):  # a single roll is closed by the code once narrated, never by hand
        call(world, "manage_hidden_roll", {"hidden_roll_id": made["members"][0]["hidden_roll_id"], "action": "resolve"}, ctx)
    done = call(world, "manage_hidden_roll", {"hidden_roll_id": made["hidden_roll_id"], "action": "resolve"}, ctx).data
    assert done["status"] == "resolved" and done["outcome"] == "success"
    assert [m["status"] for m in done["members"]] == ["resolved", "resolved"]


def test_perception_for_everyone_names_the_sheet_roll(setup):
    """Jets en un clic, lot 3 (JU-2, JU-3) : le jet de la fiche allume le bouton chez chaque joueur, le bonus vient de sa
    fiche (lu par la table) ; secret=true : le joueur touche, seul le MJ voit le résultat."""
    world, backend, tokens, pcs, ctx = setup
    assert call(world, *READ_DC, ctx).ok
    made = call(world, "hidden_roll", {"kind": "group", "check": "skill/perception", "label": "Perception", "difficulty": 13,
        "rule_ref": DC_TABLE, "secret": True, "members": [{"character_id": pc} for pc in pcs]}, ctx)
    assert made.ok, made
    sent = [args for tool, args in backend.calls if tool == "hidden_roll"][-1]
    assert sent["check"] == "skill/perception" and sent["secret"] is True and sent["expression"] == "1d20"
    assert all("expression" not in member for member in sent["members"])
    with pytest.raises(GMError) as error:
        call(world, "hidden_roll", {"kind": "requested", "label": "x", "character_id": pcs[0], "difficulty": 13,
                                    "rule_ref": DC_TABLE}, ctx)
    assert error.value.reason == "expression_required"
    with pytest.raises(GMError) as error:
        call(world, "hidden_roll", {"kind": "secret", "expression": "1d20", "label": "x", "check": "skill/stealth"}, ctx)
    assert error.value.reason == "invalid_secret_roll"
