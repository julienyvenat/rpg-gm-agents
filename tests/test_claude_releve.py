"""Script local du Claude de relève (CDC Claude comme MJ IA, lot 5 : CM-21, décision du 25/11) : il surveille la table par la
vraie passerelle (ici en mémoire, table simulée) et lance Claude Code quand la partie est confiée à ce Claude et que
personne ne la mène, avec la consigne du MJ principal, le résumé et l'état courant (CM-10)."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from tests.test_claude_crew import crew  # noqa: F401 (fixture)
from tests.test_claude_gateway import HEADERS, MINE
from tests.test_claude_play import GINA, SESSION, called, play  # noqa: F401 (fixture)

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "claude_releve.py"
spec = importlib.util.spec_from_file_location("claude_releve", SCRIPT)
releve = importlib.util.module_from_spec(spec)
sys.modules["claude_releve"] = releve
spec.loader.exec_module(releve)


class Child:
    def __init__(self):
        self.code = None

    def poll(self):
        return self.code

    def terminate(self):
        self.code = -15

    def wait(self, timeout=None):
        return self.code


@pytest.fixture
def watcher(crew):
    client, table = crew

    def post(url, headers, body):
        assert url == "https://gm-agents.test/claude/mcp" and headers["Authorization"] == f"Bearer {GINA}"
        return client.post("/claude/mcp", headers=HEADERS | headers, json=body).json()
    texts, now = [], [1000.0]

    def launch(text):
        texts.append(text)
        return Child()
    watch = releve.Watcher(releve.Gateway("https://gm-agents.test/claude/mcp", GINA, post), MINE, launch,
                           clock=lambda: now[0], log=lambda line: None)
    return watch, table, texts, now


def test_an_assistant_or_a_busy_principal_launches_nothing(watcher):
    watch, table, texts, _ = watcher
    assert watch.step() is False  # assistant de la table : jamais lancé par la relève
    table.role, table.status = "principal", "active"
    original = table.__class__.__call__

    def busy(self, tool, args, token):
        answer = original(self, tool, args, token)
        if tool == "claude_find_sessions":
            answer["items"][0] |= {"idle_s": 0, "connected": True}  # un Claude mène déjà : il attend en ce moment
        return answer
    table.__class__ = type("Busy", (table.__class__,), {"__call__": busy})
    assert watch.step() is False and texts == []


def test_a_handed_over_table_launches_claude_code_once_with_the_lead_instructions_summary_and_state(watcher):
    watch, table, texts, now = watcher
    table.role, table.status = "principal", "active"
    assert watch.step() is True
    assert watch.launches == [SESSION]
    text = texts[0]
    assert "Vous prenez la relève comme MJ principal de la campagne campaign/phare" in text
    assert "Consigne de démarrage — MJ principal" in text and "Résumé de la session" in text and "État courant" in text
    assert [args["operator_sub"] for args in called(table, "claude_session_summary")] == ["user/gina"]
    assert called(table, "claude_current_state")
    assert watch.step() is False  # Claude Code tourne : rien de plus
    watch.child.code = 1  # il s'arrête aussitôt (limite d'usage) : pas de relance en rafale
    assert watch.step() is False
    now[0] += releve.Watcher.cooldown + 1
    assert watch.step() is True and len(texts) == 2


def test_claude_code_gets_the_gateway_alone_with_a_private_config(tmp_path):
    seen = tmp_path / "seen.json"
    fake = tmp_path / "claude"
    fake.write_text("#!" + sys.executable + "\nimport json, os, stat, sys\n"
                    f"path = sys.argv[sys.argv.index('--mcp-config') + 1]\n"
                    f"json.dump({{'argv': sys.argv[1:], 'stdin': sys.stdin.read(), 'config': json.load(open(path)), "
                    f"'mode': stat.S_IMODE(os.stat(path).st_mode)}}, open({str(seen)!r}, 'w'))\n")
    fake.chmod(0o700)
    child = releve.launch_claude("Mène la partie.", "https://gm-agents.test/claude/mcp", "rpgcp_secret", str(fake))
    assert child.wait(timeout=20) == 0
    got = json.loads(seen.read_text())
    assert got["argv"][0] == "-p" and got["stdin"] == "Mène la partie."
    assert "Mène la partie." not in got["argv"]  # jamais en argument : visible des autres utilisateurs (ps)
    assert "--strict-mcp-config" in got["argv"] and got["argv"][-2:] == ["--allowedTools", "mcp__rpg"]
    assert got["config"] == {"mcpServers": {"rpg": {"type": "http", "url": "https://gm-agents.test/claude/mcp",
                                                    "headers": {"Authorization": "Bearer rpgcp_secret"}}}}
    assert got["mode"] == 0o600
    watch = releve.Watcher(None, MINE, None, log=lambda line: None)
    watch.child = child
    assert watch.running() is False and not Path(child.config_path).exists()  # effacée quand Claude Code s'arrête
    # Arrêt demandé (Ctrl-C, SIGTERM, perte de la main) : on attend sa fin, la configuration est effacée aussitôt.
    sleeper = tmp_path / "sleeper"
    sleeper.write_text("#!" + sys.executable + "\nimport sys, time\nsys.stdin.read()\ntime.sleep(60)\n")
    sleeper.chmod(0o700)
    watch.child = releve.launch_claude("x", "https://gm-agents.test/claude/mcp", "rpgcp_secret", str(sleeper))
    path = watch.child.config_path
    watch.stop()
    assert watch.child is None and not Path(path).exists()


def test_the_script_refuses_to_run_without_a_token_or_https(monkeypatch, capsys):
    monkeypatch.delenv(releve.TOKEN_ENV, raising=False)
    with pytest.raises(SystemExit):
        releve.main(["--gateway", "https://x/claude/mcp", "--campaign", MINE])
    monkeypatch.setenv(releve.TOKEN_ENV, "rpgcp_x")
    with pytest.raises(SystemExit):
        releve.main(["--gateway", "http://exemple.org/claude/mcp", "--campaign", MINE])
    assert "https" in capsys.readouterr().err


def test_a_table_handed_over_while_watching_launches_at_once(watcher):
    """La relève confie la table au Claude de ce membre (assistant jusque-là) : lancement sans attendre le silence."""
    watch, table, texts, _ = watcher
    assert watch.step() is False  # assistant
    table.role, table.status = "principal", "active"
    original = table.__class__.__call__

    def just_designated(self, tool, args, token):
        answer = original(self, tool, args, token)
        if tool == "claude_find_sessions":
            answer["items"][0]["idle_s"] = 0  # la vigie compte son silence depuis la désignation
        return answer
    table.__class__ = type("Handed", (table.__class__,), {"__call__": just_designated})
    assert watch.step() is True and len(texts) == 1


def test_claude_code_is_stopped_when_the_member_loses_the_lead(watcher):
    watch, table, texts, _ = watcher
    table.role, table.status = "principal", "active"
    assert watch.step() is True
    child = watch.child
    table.role, table.status = "assistant", "assistant"  # l'hôte a confié la partie à un autre
    assert watch.step() is False
    assert child.code == -15 and watch.child is None
