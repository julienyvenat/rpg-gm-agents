"""Reprise au démarrage (YVE-541) : seul le service principal (`serve`), qui joue les tours et les générations de
l'architecte, reprend les siens après un arrêt brutal. Les autres processus sur la même base (`prepare --watch`,
`identities --watch`, `translate-rules`, MCP stdio) ne touchent jamais aux tours ni aux générations en cours."""
import threading

import pytest
from sqlmodel import Session, select

from rpg_gm_agents.cli import main
from rpg_gm_agents.db import GameSession, GenerationJob, Turn, TurnEvent, make_engine
from tests.support.env import CAMPAIGN, Env, action_script, parse_sse

UNI = "codex:universe/aria"


@pytest.fixture
def db(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'gm-agents.sqlite'}"
    for name in ("GM_AGENTS_HUB_URL", "GM_AGENTS_ENV", "LLM_PROVIDER", "GM_AGENTS_DATABASE_URL", "GM_AGENTS_TOKEN_DIR",
                 *(f"{s}_MCP_URL" for s in ("RULES", "CHARACTERS", "CODEX", "MEDIA", "HUB", "TABLE"))):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GM_AGENTS_DATABASE_URL", url)  # les commandes lancées construisent leurs services sur cette base
    return url


def _running_rows(engine) -> None:
    """Un tour et une génération de l'architecte `running`, comme pendant une partie."""
    with Session(engine) as s:
        s.add(GameSession(id="s1", campaign_ref=CAMPAIGN, universe_ref=UNI, edition_id="e", owner_sub="user/mj"))
        s.flush()
        s.add(Turn(session_id="s1", seq=1, operation_id="op-1", actor_ref="characters:character/x", input_hash="h"))
        s.add(GenerationJob(created_by="user/mj", campaign_ref=CAMPAIGN, universe_ref=UNI, edition_id="e",
                            instruction_hash="h", status="running"))
        s.commit()


def _statuses(engine):
    with Session(engine) as s:
        return (s.exec(select(Turn.status)).all(), s.exec(select(GenerationJob.status)).all(),
                [e.data for e in s.exec(select(TurnEvent).where(TurnEvent.event == "error")).all()])


OTHER_PROCESSES = {
    "prepare": lambda: main(["prepare", "--scene", "universe/aria:scene/dock"]),
    "identities": lambda: main(["identities", "--universe", "universe/aria"]),
    "translate-rules": lambda: main(["translate-rules", "--target", "rule/x"]),
    "mcp-stdio": lambda: __import__("rpg_gm_agents.api.app", fromlist=["create_app"]).create_app(),
}


def test_prepare_started_during_a_turn_lets_the_turn_finish(tmp_path, db):
    """Constat de Julien (31/12) : le démarrage de `rpg-gm-agents-prepare` marquait échoué le tour en cours."""
    e = Env(tmp_path, engine=make_engine(db))
    sid = e.create_session().json()["id"]
    in_llm, release = threading.Event(), threading.Event()

    def hold(item):
        def wait(_request):
            in_llm.set()  # le tour est `running` en base, le modèle rédige
            assert release.wait(20)
            return item
        return wait

    script = action_script(e.pc)
    e.provider.push(hold(script[0]), *script[1:])
    result = {}
    turn = threading.Thread(target=lambda: result.update(r=e.turn(sid)))
    turn.start()
    try:
        assert in_llm.wait(20)
        with Session(e.services.engine) as s:
            assert s.exec(select(Turn.status)).all() == ["running"]
        main(["prepare", "--scene", "universe/aria:scene/dock"])  # vraie commande, vraie construction des services
    finally:
        release.set()
        turn.join(30)
    events = parse_sse(result["r"].text)
    assert events[-1]["event"] == "turn.completed", events[-1]
    assert _statuses(e.services.engine)[::2] == (["completed"], [])


@pytest.mark.parametrize("command", sorted(OTHER_PROCESSES))
def test_other_processes_never_recover_the_main_service_work(db, command):
    engine = make_engine(db)
    from rpg_gm_agents.services import build_services
    build_services(engine=engine)  # schéma créé par le service principal
    _running_rows(engine)
    OTHER_PROCESSES[command]()
    assert _statuses(engine) == (["running"], ["running"], [])


def test_main_service_still_recovers_after_a_real_crash(db, monkeypatch):
    import uvicorn
    engine = make_engine(db)
    from rpg_gm_agents.services import build_services
    build_services(engine=engine)
    _running_rows(engine)  # le service principal a été tué en plein tour et en pleine génération
    served = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: served.append(app))
    assert main(["serve"]) == 0 and served
    turns, jobs, errors = _statuses(engine)
    assert turns == ["failed"] and jobs == ["failed"]
    assert errors[0]["error"]["details"] == [{"code": "turn_interrupted"}]
