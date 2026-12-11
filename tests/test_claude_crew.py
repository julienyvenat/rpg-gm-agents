"""Plusieurs Claude MJ à la passerelle (CDC Claude comme MJ IA, lot 5 : CM-19 à CM-21) et consignes de démarrage (lot 6 :
CM-17). La table est simulée ; elle fait foi pour le rôle de chaque Claude (principal ou assistant, choisi par l'hôte).
La chaîne réelle est testée dans rpg-table (tests/test_claude_relief.py, tests/test_claude_gm_gateway_real.py)."""
import pytest

from rpg_gm_agents import claude_consignes
from rpg_gm_agents.claude_play import HINTS
from tests.test_claude_gateway import MINE, PLAYED, Rpc
from tests.test_claude_play import ANA, FIGHT, GINA, SESSION, called, play  # noqa: F401 (fixture)


@pytest.fixture
def crew(play):
    client, table = play
    original = table.__class__.__call__

    def seat(self, tool, args, token):
        if tool == "claude_find_sessions" and args["operator_sub"] == "user/gina":
            self.calls.append((tool, dict(args), token))
            return {"items": [{"session_id": SESSION, "status": self.status, "role": self.role, "idle_s": None,
                               "connected": None if self.role == "assistant" else False}]}
        if tool == "claude_send_note":
            self.calls.append((tool, dict(args), token))
            return {"operation_id": args["operation_id"], "event_id": "n1", "seq": 9, "role": self.role}
        return original(self, tool, args, token)
    table.role, table.status = "assistant", "assistant"
    table.__class__ = type("CrewTable", (table.__class__,), {"__call__": seat})
    return client, table


def test_an_assistant_follows_the_game_and_proposes_but_never_speaks_to_the_table(crew):
    client, table = crew
    rpc = Rpc(client, GINA)
    failed, body = rpc.call("gm_wait_for_event", campaign_ref=MINE, timeout_s=3)
    assert not failed
    failed, body = rpc.call("gm_send_note", campaign_ref=MINE, kind="npc", speaker="Le tavernier",
                            text="« Personne ne monte plus au phare. »")
    assert not failed and body["role"] == "assistant"
    sent = called(table, "claude_send_note")[0]
    assert sent | {"operation_id": None} == {"session_id": SESSION, "operator_sub": "user/gina", "operation_id": None,
                                             "text": "« Personne ne monte plus au phare. »", "kind": "npc",
                                             "speaker": "Le tavernier", "lang": "fr"}
    rpc.call("gm_send_note", campaign_ref=MINE, kind="npc", speaker="Le tavernier", text="« Personne ne monte plus au phare. »")
    operations = [args["operation_id"] for args in called(table, "claude_send_note")]
    assert operations[0] == operations[1]  # une note rejouée (coupure) n'est envoyée qu'une fois
    # Une seule voix narrative (CM-19) : rien de ce qui parle à la table ou la change ne part pour un assistant.
    before = len(table.calls)
    for name, arguments in (("gm_narrate", {"text": "Le vent se lève."}), ("gm_write_summary", {"text": "Résumé."}),
                            ("gm_set_mode", {"mode": "combat"}),
                            ("gm_request_roll", {"expression": "1d20", "label": "Perception", "secret": True}),
                            *FIGHT):
        failed, body = rpc.call(name, campaign_ref=MINE, **arguments)
        assert failed and body["error"] == {"code": "claude_assistant_only", "hint": HINTS["claude_assistant_only"]}, name
    assert {tool for tool, _, _ in table.calls[before:]} <= {"claude_find_sessions"}


def test_the_principal_briefs_its_assistants_and_lists_its_tables(crew):
    client, table = crew
    table.role, table.status = "principal", "active"
    rpc = Rpc(client, GINA)
    failed, body = rpc.call("gm_send_note", campaign_ref=MINE, text="Gère les gobelins au prochain combat.")
    assert not failed and called(table, "claude_send_note")[0]["kind"] == "note"
    failed, body = rpc.call("gm_my_tables", campaign_ref=MINE)
    assert not failed and body["tables"] == [{"session_id": SESSION, "status": "active", "role": "principal", "idle_s": None,
                                              "connected": False}]
    assert not rpc.call("gm_narrate", campaign_ref=MINE, text="Le vent se lève.")[0]


def test_a_member_without_a_table_sees_an_empty_list(play):
    client, _ = play
    table_less = Rpc(client, GINA)
    failed, body = table_less.call("gm_my_tables", campaign_ref=PLAYED)
    assert failed and body["error"]["code"] == "not_found"  # profil joueur dans cette campagne


# ---- consignes de démarrage (CM-17) ----

def resources(client, token):
    return {r["uri"] for r in Rpc(client, token).post("resources/list").json()["result"]["resources"]}


def read(client, token, uri):
    return Rpc(client, token).post("resources/read", {"uri": uri}).json()


def test_start_instructions_come_in_three_versions_by_profile(play):
    client, _ = play
    gm = {claude_consignes.uri(v, lang) for v in ("mj-principal", "mj-assistant", "aide-joueur") for lang in ("fr", "en")}
    assert resources(client, GINA) == gm  # MJ d'une campagne, joueur d'une autre : les trois versions
    player = {claude_consignes.uri("aide-joueur", lang) for lang in ("fr", "en")}
    assert resources(client, ANA) == player
    denied = read(client, ANA, claude_consignes.uri("mj-principal", "fr"))
    assert "error" in denied and denied["error"]["message"] == "not_found"


@pytest.mark.parametrize("version,musts", [
    ("mj-principal", ("gm_wait_for_event", "jamais de dés", "difficulté", "issue", "relève", "gm_write_summary",
                      "gm_pose_condition", "gm_place_zone", "gm_combat")),
    ("mj-assistant", ("gm_send_note", "jamais à la table", "jamais de dés", "difficulté", "dernier mot", "relève")),
    ("aide-joueur", ("ne proposez aucune action", "ne jouez pas", "ce que voit le joueur", "jamais de dés")),
])
def test_each_start_instruction_states_the_role_the_tools_and_the_rules(play, version, musts):
    client, _ = play
    text = read(client, GINA, claude_consignes.uri(version, "fr"))["result"]["contents"][0]["text"]
    lowered = text.lower()
    assert all(must.lower() in lowered for must in musts), [m for m in musts if m.lower() not in lowered]
    english = read(client, GINA, claude_consignes.uri(version, "en"))["result"]["contents"][0]["text"]
    assert english != text and "dice" in english.lower()


@pytest.mark.parametrize("lang,musts", [
    ("fr", ("## pièges et zones d'effet", "avant", "gm_place_zone", "hidden", "gm_reveal_zone", "discovered",
            "sort de zone", "gm_apply_zone", "jamais en narration seule")),
    ("en", ("## traps and area effects", "before", "gm_place_zone", "hidden", "gm_reveal_zone", "discovered",
            "area spell", "gm_apply_zone", "never by narration alone")),
])
def test_lead_instruction_says_when_to_place_a_trap_and_an_area(play, lang, musts):
    """Recette avec un vrai Claude (lot 7) : sans règle explicite, il résolvait un piège par un simple jet caché et un sort de
    zone par la narration ; la consigne dit quand poser la zone, pas seulement quels outils existent."""
    client, _ = play
    lowered = read(client, GINA, claude_consignes.uri("mj-principal", lang))["result"]["contents"][0]["text"].lower()
    assert [m for m in musts if m.lower() not in lowered] == []


def test_a_principal_turned_assistant_is_refused_at_once_despite_the_cache(crew):
    """Écrire à la table relit le rôle sans cache : un principal devenu assistant (relève, choix de l'hôte) n'écrit plus."""
    client, table = crew
    table.role, table.status = "principal", "active"
    rpc = Rpc(client, GINA)
    assert not rpc.call("gm_wait_for_event", campaign_ref=MINE, timeout_s=3)[0]  # rôle gardé en cache
    table.role, table.status = "assistant", "assistant"
    for name, arguments in (("gm_set_mode", {"mode": "combat"}),
                            ("gm_request_roll", {"expression": "1d20", "label": "Perception", "secret": True})):
        failed, body = rpc.call(name, campaign_ref=MINE, **arguments)
        assert failed and body["error"]["code"] == "claude_assistant_only", name
    assert not called(table, "set_mode") and not called(table, "hidden_roll")
