"""Garde de la démonstration scripts/demo_mj_ia.py (MJ IA fake, 2 joueurs, 3 tours, HTTP réel en loopback, ambiance STUB)."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_demo_mj_ia_runs_end_to_end_with_stub_ambiance():
    done = subprocess.run([sys.executable, "scripts/demo_mj_ia.py", "--ambiance", "stub"], cwd=ROOT, capture_output=True,
                          text=True, timeout=120)
    assert done.returncode == 0, done.stdout[-800:] + done.stderr[-800:]
    assert "=== TOUR 3 ===" in done.stdout and "STUB local" in done.stdout
    assert done.stdout.count("POST /turns -> 200") == 6 and done.stdout.count("open_scene(") == 2
    assert "OK : 6 actions de 2 joueurs sur 3 tours" in done.stdout
