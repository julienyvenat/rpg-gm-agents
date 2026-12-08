"""XP et montée de niveau (CDC XP-4) : le Claude MJ attribue l'XP du combat qu'il termine et propose les jalons atteints.

rpg-characters est simulé ici (ses règles de partage, d'absents et de validation sont testées dans rpg-characters,
tests/test_experience.py) ; on vérifie ce que la passerelle envoie, avec quelle campagne et quelle idempotence."""
from rpg_gm_agents.mcp_clients.backend import CallableBackend, ToolResult
from tests.test_claude_gateway import MINE, Rpc
from tests.test_claude_play import GINA, ANA, GOBLIN, HERO, SESSION, play  # noqa: F401


def characters_backend(client, mode="xp"):
    calls = []

    def characters(tool, args, token):
        calls.append((tool, dict(args)))
        if tool == "award_xp":
            if mode != "xp":
                return ToolResult(False, {"error": {"code": "progression_mode"}}, "progression_mode")
            return {"id": "award/1", "status": "applied", "total": 150, "share": 75,
                    "recipients": [{"character_id": "character/a"}, {"character_id": "character/b"}]}
        if tool == "award_milestone":
            return {"id": "award/2", "status": "proposed", "title": args["title"], "recipients": []}
        if tool == "get_campaign_progression":
            return {"campaign_ref": MINE, "progression": {"mode": mode}, "characters": [], "awards": []}
        return {}
    client.app.state.services.registry._backends["characters"] = CallableBackend(characters)
    return calls


def fight(rpc):
    rpc.call("gm_wait_for_event", campaign_ref=MINE)
    assert rpc.call("gm_combat", campaign_ref=MINE, action="start", token_ids=[GOBLIN, HERO])[1]["applied"] is True


def test_ending_a_fight_awards_the_engine_xp_once(play):
    client, table = play
    calls = characters_backend(client)
    rpc = Rpc(client, GINA)
    fight(rpc)
    failed, body = rpc.call("gm_combat", campaign_ref=MINE, action="end", reason="Les gobelins du phare",
                            defeated=[{"monster": "monster/goblin-warrior", "count": 3}])
    assert not failed and body["applied"] is True
    assert body["xp"] == {"awarded": True, "total": 150, "share": 75, "recipients": 2}
    (tool, args), = [c for c in calls if c[0] == "award_xp"]
    assert args["campaign"] == "phare" and args["source"] == "encounter" and args["reason"] == "Les gobelins du phare"
    assert args["creatures"] == [{"count": 3, "monster": "monster/goblin-warrior"}]
    assert args["session_ref"] == "session/" + SESSION
    # Réponse perdue, fin rejouée : la table ne change pas, aucune XP de plus.
    replay = rpc.call("gm_combat", campaign_ref=MINE, action="end", defeated=[{"monster": "monster/goblin-warrior", "count": 3}])[1]
    assert replay["applied"] is False and "xp" not in replay
    assert len([c for c in calls if c[0] == "award_xp"]) == 1


def test_a_milestone_campaign_keeps_the_fight_ended_and_says_why_no_xp(play):
    client, table = play
    characters_backend(client, mode="milestones")
    rpc = Rpc(client, GINA)
    fight(rpc)
    body = rpc.call("gm_combat", campaign_ref=MINE, action="end", defeated=[{"cr": "1/4"}])[1]
    assert body["applied"] is True and body["xp"] == {"awarded": False, "code": "progression_mode"}
    assert rpc.call("gm_combat", campaign_ref=MINE, action="next", from_token_id=GOBLIN, defeated=[{"cr": "1"}])[0] is True
    assert rpc.call("gm_combat", campaign_ref=MINE, action="end", defeated=[{"cr": "99"}])[0] is True


def test_claude_proposes_milestones_and_reads_progression_but_a_player_cannot(play):
    client, table = play
    calls = characters_backend(client, mode="milestones")
    rpc = Rpc(client, GINA)
    failed, body = rpc.call("gm_propose_milestone", campaign_ref=MINE, title="Le Phare des Brumes",
                            milestone_ref="codex:scenario/phare#fin-chapitre-1")
    assert not failed and body["status"] == "proposed"
    again = rpc.call("gm_propose_milestone", campaign_ref=MINE, title="Le Phare des Brumes",
                     milestone_ref="codex:scenario/phare#fin-chapitre-1")[1]
    first, second = [args for tool, args in calls if tool == "award_milestone"]
    assert first["operation_id"] == second["operation_id"] and first["campaign"] == "phare" and again["status"] == "proposed"
    assert rpc.call("gm_progression", campaign_ref=MINE)[1]["progression"]["mode"] == "milestones"
    player = Rpc(client, ANA)
    assert "gm_propose_milestone" not in player.tools()
    assert player.call("gm_propose_milestone", campaign_ref=MINE, title="Triche")[0] is True
