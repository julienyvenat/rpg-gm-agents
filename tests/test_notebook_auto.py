"""Carnet du joueur, lot 2 (CJ-2, CJ-3, CJ-9) : entrées automatiques écrites dans le carnet de chaque PJ présent, avec
seulement ce que le personnage sait. Faux hub (participants présents), faux codex (projection joueur par campagne), faux
rpg-characters qui garde les appels `record_notebook_entry`."""
import copy

from sqlmodel import Session

from rpg_gm_agents.agents import notebook_keeper
from rpg_gm_agents.db import NotebookAutoEntry
from rpg_gm_agents.mcp_clients.backend import CallableBackend, ToolResult
from tests.test_campaign_memory_keeper import CAMP, env, headers, link, play

SECRET = "Le forgeron cache le sceau du culte sous son enclume"


def notebook_env(tmp_path, *, revealed, present="pc"):
    e = env(tmp_path)
    registry = e.services.registry
    registry.codex_player_projection = True
    e.revealed = revealed  # projection joueur de la campagne : id → fiche ; absent = non révélé (not_found)
    e.present = [getattr(e, p) for p in present.split()] if present else []
    hub = e.hub.handler

    def hub_handler(tool, args, token):
        out = hub(tool, args, token)
        if tool == "get_session_context":
            out["participants"] = [] if e.hub.state == "closed" else [
                {"role": "player", "user_id": f"user/{pc}", "character_ref": f"characters:character/{pc}"}
                for pc in e.present] + [{"role": "gm", "user_id": "user/mj", "character_ref": None}]
            out["total"] = len(out["participants"])
        return out
    registry._backends["hub"] = CallableBackend(hub_handler)
    codex = registry._backends["codex"]

    def codex_handler(tool, args, token):
        if tool in ("get_npc", "get_location") and args.get("view") == "player":
            ident = args.get("npc_id") or args.get("location_id")
            if ident not in e.revealed:
                return ToolResult(False, {"error": {"code": "not_found"}}, "not_found")
            found = {"id": ident, **copy.deepcopy(e.revealed[ident])}
            return {"location": found, "relations": {"items": [], "total": 0}} if tool == "get_location" else found
        return codex.call(tool, args, token=token, request_id="test")
    registry._backends["codex"] = CallableBackend(codex_handler)
    chars = registry._backends["characters"]
    e.notebook = []

    def characters(tool, args, token):
        if tool == "record_notebook_entry":
            e.notebook.append(copy.deepcopy(args))
            return {"id": "x", "character_id": args["ident"], "kind": args["kind"], "source": "automatic",
                    "codex_ref": args["codex_ref"], "version": 1}
        return chars.call(tool, args, token=token, request_id="test")
    registry._backends["characters"] = CallableBackend(characters)
    return e


def notebook_requests(e):
    return [r for r in e.provider.requests if r.response_schema and r.response_schema.get("title") == "NotebookObservations"]


def scene_end(e, sid):
    r = e.client.post(f"/api/v1/sessions/{sid}/memory/scene-end", headers=headers(e), json={})
    assert r.status_code in (200, 202), r.text
    e.drain()


def say(e, sid, text, visibility="all"):
    e.services.memory.append(sid, "player" if visibility == "all" else "gm", text, visibility=visibility)


MAELLE = {"name": {"text": "Maëlle", "content_lang": "fr"}, "data": {"role": {"text": "passeuse du port", "content_lang": "fr"}}}
QUAI = {"name": {"text": "le quai", "content_lang": "fr"}, "body": "Un quai de pierre noyé de brume."}


def test_a_met_npc_reaches_each_present_player_with_name_and_known_facts_not_an_absent_one(tmp_path):
    e = notebook_env(tmp_path, revealed={"npc/maelle": MAELLE, "location/quai": QUAI})
    sid = play(e, ["Je débarque sur le quai et je salue Maëlle, merci pour la traversée."])
    link(e, sid)
    scene_end(e, sid)
    by_ref = {(n["ident"], n["codex_ref"]): n for n in e.notebook}
    maelle = by_ref[(e.pc, "codex:npc/maelle")]
    assert maelle["kind"] == "npc" and maelle["title"] == "Maëlle" and "passeuse du port" in maelle["content"]
    assert by_ref[(e.pc, "codex:location/quai")]["kind"] == "place"
    assert {n["ident"] for n in e.notebook} == {e.pc}  # Borin n'était pas là : rien dans son carnet
    assert all(n["lang"] == "fr" for n in e.notebook)
    # Le modèle ne voit jamais un identifiant du codex (un id donnerait un nom non révélé).
    sent = " ".join(m.content or "" for r in notebook_requests(e) for m in r.messages)
    assert "npc/" not in sent and "location/" not in sent


def test_an_unnamed_npc_appears_by_its_description_then_the_same_entry_takes_its_revealed_name(tmp_path):
    stranger = {"data": {"appearance": {"text": "le marchand balafré", "content_lang": "fr"}}}
    e = notebook_env(tmp_path, revealed={"npc/tobias": stranger})
    sid = play(e, ["J'achète une lanterne au marchand balafré."])
    link(e, sid)
    scene_end(e, sid)
    assert [(n["codex_ref"], n["title"]) for n in e.notebook] == [("codex:npc/tobias", "le marchand balafré")]
    assert "Tobias" not in " ".join(m.content or "" for r in notebook_requests(e) for m in r.messages)
    e.revealed["npc/tobias"] = {"name": {"text": "Tobias", "content_lang": "fr"}, **stranger}  # le MJ révèle le nom
    say(e, sid, "Elarion: Merci Tobias, à bientôt.")
    scene_end(e, sid)
    assert [(n["codex_ref"], n["title"]) for n in e.notebook] == [
        ("codex:npc/tobias", "le marchand balafré"), ("codex:npc/tobias", "Tobias")]  # même entrée, mise à jour


def test_no_gm_field_nor_secret_ever_reaches_an_entry_or_the_model(tmp_path):
    smith = {"name": {"text": "Brann", "content_lang": "fr"},
             "data": {"role": {"text": "forgeron du village", "content_lang": "fr"}, "gm_secret": SECRET},
             "gm_notes": SECRET}  # défense en profondeur : le codex ne devrait déjà rien en envoyer
    e = notebook_env(tmp_path, revealed={"npc/maelle": smith})
    sid = play(e, ["Je salue Brann à la forge."])
    say(e, sid, f"Note du MJ : {SECRET}. Brann ment.", visibility="gm")
    link(e, sid)
    scene_end(e, sid)
    entry = next(n for n in e.notebook if n["codex_ref"] == "codex:npc/maelle")
    assert entry["title"] == "Brann" and "forgeron du village" in entry["content"]
    assert SECRET not in str(e.notebook)
    assert notebook_requests(e) and SECRET not in " ".join(m.content or "" for r in notebook_requests(e) for m in r.messages)


def test_meeting_the_npc_again_writes_nothing_new(tmp_path):
    e = notebook_env(tmp_path, revealed={"npc/maelle": MAELLE})
    sid = play(e, ["Je salue Maëlle."])
    link(e, sid)
    scene_end(e, sid)
    assert len(e.notebook) == 1
    say(e, sid, "Elarion: Re-bonjour Maëlle !")
    scene_end(e, sid)
    assert len(e.notebook) == 1  # même entrée, rien de changé : aucun appel (ni doublon, ni entrée supprimée recréée)
    assert len(notebook_requests(e)) == 2


def test_the_final_pass_after_the_hub_closed_writes_to_the_characters_of_the_session(tmp_path):
    e = notebook_env(tmp_path, revealed={"npc/maelle": MAELLE})
    sid = play(e, ["Je salue Maëlle."])
    link(e, sid)
    e.hub.state = "closed"  # le hub ne donne plus de participants
    closed = e.client.post(f"/api/v1/sessions/{sid}/close", headers=headers(e))
    assert closed.status_code == 200
    e.drain()
    assert {n["ident"] for n in e.notebook} == {e.pc, e.pc2}  # PJ de la séance du MJ IA


def test_nobody_present_means_no_model_call(tmp_path):
    e = notebook_env(tmp_path, revealed={"npc/maelle": MAELLE}, present="")
    sid = play(e, ["Je salue Maëlle."])
    link(e, sid)
    scene_end(e, sid)
    assert not e.notebook and not notebook_requests(e)


def test_the_model_never_chooses_a_reference():
    revealed = [notebook_keeper.Revealed("codex:npc/brann", "npc", "Brann", ["forgeron du village"])]
    known = [{"kind": "npc", "codex_ref": "codex:noted_npc/le-vieil-homme", "title": "le vieil homme", "content": "Boite."}]
    obs = [notebook_keeper.NotebookObservation(kind="place", revealed="r1", title="Forge"),  # autre type : ignoré
           notebook_keeper.NotebookObservation(kind="npc", revealed="r9", slug="../npc/x", title="Inconnu"),
           notebook_keeper.NotebookObservation(kind="npc", revealed="r1", known="k1", title="Brann", text="Il boite.")]
    out = notebook_keeper.entries(obs, revealed, known)
    assert [o["codex_ref"] for o in out] == ["codex:noted_place/forge", "codex:noted_npc/npc-x",
                                             "codex:noted_npc/le-vieil-homme"]
    assert out[-1]["title"] == "Brann" and out[-1]["content"] == "forgeron du village\nIl boite."


def test_what_one_character_learned_never_reaches_another_one(tmp_path):
    e = notebook_env(tmp_path, revealed={"npc/maelle": MAELLE}, present="pc pc2")
    sid = play(e, ["Je salue Maëlle."])
    with Session(e.services.engine) as db:  # Elarion, seul lors d'une séance précédente, a appris un fait
        db.add(NotebookAutoEntry(campaign_ref=CAMP, character_id=e.pc, codex_ref="codex:npc/maelle", kind="npc",
                                 title="Maëlle", content="Elle cache une dague sous sa cape."))
        db.commit()
    link(e, sid)
    scene_end(e, sid)
    borin = [n for n in e.notebook if n["ident"] == e.pc2]
    assert borin and "dague" not in str(borin)
    asked = [" ".join(m.content or "" for m in r.messages) for r in notebook_requests(e)]
    assert len(asked) == 2 and sum("dague" in a for a in asked) == 1  # un appel par carnet différent


def test_a_notebook_failure_never_stops_the_campaign_memory(tmp_path):
    e = notebook_env(tmp_path, revealed={"npc/maelle": MAELLE})
    registry = e.services.registry
    chars = registry._backends["characters"]

    def broken(tool, args, token):
        if tool == "record_notebook_entry":
            raise RuntimeError("boom")
        return chars.handler(tool, args, token)
    registry._backends["characters"] = CallableBackend(broken)
    sid = play(e, ["Je débarque sur le quai et je salue Maëlle, merci pour la traversée."])
    link(e, sid)
    scene_end(e, sid)
    status = e.services.campaign_memory.status(sid)
    assert e.hub.by_kind("npc") and status["upto_seq"] > 0 and status["counts"]["notebook_failed"] == 1
