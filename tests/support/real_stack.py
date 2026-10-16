"""Pile de VRAIS services frères (hub, rules, codex, characters, media) en processus séparés, pour l'intégration.

Chaque service tourne avec SON venv (`<repo>/.venv/bin/python`), base SQLite et données dans un dossier temporaire,
sur un port libre ; les jetons viennent du VRAI hub (émission machine-à-machine pour gm-agents, jetons utilisateur pour
le seed). Rien n'est écrit dans les dépôts frères. Voir docs/integration.md.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[3]  # /…/rpg-platform
SUPPORT = Path(__file__).resolve().parent
EDITION = "dnd5e-srd-5.2.1"
UNIVERSE = "universe/aria"
SERVICES = ("hub", "rules", "characters", "codex", "media")


def sibling_python(name: str) -> Path:
    return ROOT / f"rpg-{name}" / ".venv" / "bin" / "python"


def missing_reason() -> str | None:
    """Pourquoi la pile ne peut pas démarrer (None : tout est là)."""
    if os.environ.get("GM_AGENTS_SKIP_REAL_SERVICES"):
        return "GM_AGENTS_SKIP_REAL_SERVICES est défini"
    for s in SERVICES:
        if not (ROOT / f"rpg-{s}" / f"rpg_{s}").is_dir():
            return f"sources de rpg-{s} introuvables"
    for s in ("rules", "characters", "codex", "media"):
        if not sibling_python(s).exists():
            return f"venv de rpg-{s} introuvable ({sibling_python(s)})"
    if not (ROOT / "rpg-rules" / "data" / "dnd5e" / "srd-5.2.1").is_dir():
        return "données SRD de rpg-rules absentes"
    return None


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class Stack:
    tmp: Path
    procs: dict[str, subprocess.Popen] = field(default_factory=dict)
    logs: dict[str, Path] = field(default_factory=dict)
    urls: dict[str, str] = field(default_factory=dict)
    hub: dict = field(default_factory=dict)
    seed: dict = field(default_factory=dict)

    # ---- cycle de vie ----
    def start(self) -> "Stack":
        try:
            self._start_hub()
            self._start_services()
            self._seed()
        except BaseException:
            self.stop()
            raise
        return self

    def stop(self) -> None:
        for p in self.procs.values():
            if p.poll() is None:
                p.terminate()
        for p in self.procs.values():
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()

    def log_tail(self, name: str, n: int = 1500) -> str:
        try:
            return self.logs[name].read_text(errors="replace")[-n:]
        except OSError:
            return ""

    # ---- hub ----
    def _start_hub(self) -> None:
        deps = self.tmp / "hubdeps"
        deps.mkdir()
        r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--target", str(deps), "argon2-cffi",
                            "alembic", "psycopg[binary]"], capture_output=True)
        if r.returncode != 0:
            raise StackUnavailable("dépendances du hub indisponibles (réseau ?)")
        (self.tmp / "hub").mkdir()
        env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(ROOT / "rpg-hub"), str(deps)]))
        proc = subprocess.Popen([sys.executable, str(SUPPORT / "world_hub.py"), str(self.tmp / "hub"),
                                 str(self.tmp / "members")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, cwd=str(self.tmp / "hub"), env=env)
        self.procs["hub"] = proc
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError("hub: démarrage impossible : " + proc.stderr.read()[-800:])
        self.hub = json.loads(line)
        self.urls["hub"] = self.hub["origin"]

    def hub_cmd(self, **cmd) -> dict:
        p = self.procs["hub"]
        p.stdin.write(json.dumps(cmd) + "\n")
        p.stdin.flush()
        return json.loads(p.stdout.readline())

    def user_token(self, user: str, service: str) -> str:
        return self.hub_cmd(op="user_token", user=user, aud=f"rpg-{service}")["token"]

    def refresh_membership_tokens(self) -> None:
        self.hub_cmd(op="membership_files")

    # ---- services ----
    def _env(self, name: str, port: int) -> dict[str, str]:
        hub, p = self.urls["hub"], name.upper()
        base = {f"{p}_DEVELOPMENT": "true", f"{p}_JWT_ISSUER": hub, f"{p}_JWKS_URL": hub + "/.well-known/jwks.json",
                f"{p}_DATA_DIR": str(self.tmp / name), f"{p}_HUB_ORIGIN": hub}
        members = self.tmp / "members"
        if name == "codex":
            base |= {"CODEX_DATABASE_URL": "sqlite:///" + str(self.tmp / "codex.sqlite"),
                     "CODEX_RULES_ORIGIN": self.urls["rules"], "CODEX_HUB_MEMBERSHIP_TOKEN_FILE": str(members / "codex.token"),
                     "CODEX_UI_ORIGIN": f"http://127.0.0.1:{port}"}
        elif name == "characters":
            base |= {"CHARACTERS_RULES_ORIGIN": self.urls["rules"], "CHARACTERS_CODEX_ORIGIN": self.urls["codex"],
                     "CHARACTERS_HUB_TOKEN_FILE": str(members / "characters.token"),
                     "CHARACTERS_CODEX_TOKEN_FILE": str(self.tmp / "codex-owner.token"),
                     "CHARACTERS_RULES_TRANSPORT": "rest", "CHARACTERS_UI_ORIGIN": f"http://127.0.0.1:{port}"}
        elif name == "media":
            base |= {"MEDIA_DATABASE_URL": "sqlite:///" + str(self.tmp / "media.sqlite"),
                     "MEDIA_HUB_TOKEN_FILE": str(members / "media.token"), "MEDIA_JWKS_FILE": self._jwks_file()}
            base["MEDIA_JWKS_URL"] = "https://hub.invalid/.well-known/jwks.json"  # validé https, non utilisé (fichier)
        return base

    def _jwks_file(self) -> str:
        """Clés publiques du vrai hub, en fichier : IdentityVerifier de rpg-media exige un JWKS https même en dev."""
        path = self.tmp / "hub-jwks.json"
        if not path.exists():
            path.write_text(httpx.get(self.urls["hub"] + "/.well-known/jwks.json", timeout=10, trust_env=False).text)
        return str(path)

    def _spawn(self, name: str, argv: list[str], env: dict[str, str]) -> None:
        port = int(argv[argv.index("--port") + 1])
        self.urls[name] = f"http://127.0.0.1:{port}"
        self.logs[name] = self.tmp / f"{name}.log"
        (self.tmp / name).mkdir(exist_ok=True)
        full = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHONPATH", "VIRTUAL_ENV"))}
        cmd = [str(SUPPORT / "media_launcher.py"), str(port)] if name == "media" else ["-m", f"rpg_{name}.cli", *argv]
        proc = subprocess.Popen([str(sibling_python(name)), *cmd],
                                stdout=open(self.logs[name], "w"), stderr=subprocess.STDOUT, cwd=str(self.tmp / name),
                                env=full | env)
        self.procs[name] = proc

    def _wait(self, name: str, timeout: float = 90.0) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.procs[name].poll() is not None:
                raise RuntimeError(f"{name} s'est arrêté : {self.log_tail(name)}")
            try:
                if httpx.get(self.urls[name] + "/healthz", timeout=2, trust_env=False).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.3)
        raise RuntimeError(f"{name} n'a pas démarré : {self.log_tail(name)}")

    def _start_services(self) -> None:
        rp = free_port()
        self.urls["rules"] = f"http://127.0.0.1:{rp}"
        self._spawn("rules", ["serve", "--port", str(rp), "--data", str(ROOT / "rpg-rules" / "data"),
                              "--db", str(self.tmp / "rules.sqlite")], {})
        cp = free_port()
        self.urls["codex"] = f"http://127.0.0.1:{cp}"
        migrate = subprocess.run([str(sibling_python("codex")), "-m", "rpg_codex.cli", "migrate"], capture_output=True,
                                 text=True, cwd=str(self.tmp), env=os.environ | self._env("codex", cp))
        if migrate.returncode != 0:
            raise RuntimeError("codex migrate: " + (migrate.stdout + migrate.stderr)[-500:])
        self._spawn("codex", ["serve", "--port", str(cp)], self._env("codex", cp))
        self._wait("rules")
        self._wait("codex")
        # characters vérifie l'univers par GET /api/v1/universes/<id> SANS campagne : codex n'y répond qu'au propriétaire
        # (404 pour tout service, y compris characters). On lui donne donc le jeton utilisateur du propriétaire.
        owner = self.tmp / "codex-owner.token"
        owner.touch(mode=0o600)
        owner.write_text(self.user_token("admin", "codex"))
        hp = free_port()
        self._spawn("characters", ["serve", "--port", str(hp)], self._env("characters", hp))
        self._wait("characters")
        mp = free_port()
        self._spawn("media", ["serve", "--port", str(mp)], self._env("media", mp))
        self._wait("media")

    # ---- seed ----
    def api(self, service: str, method: str, path: str, token: str, **kw) -> httpx.Response:
        r = httpx.request(method, self.urls[service] + path, headers={"Authorization": "Bearer " + token}, timeout=30,
                          trust_env=False, **kw)
        if r.status_code >= 300:
            raise RuntimeError(f"seed {service} {method} {path} -> {r.status_code} {r.text[:400]}")
        return r

    def _seed_codex(self) -> None:
        tok = self.user_token("admin", "codex")  # propriétaire de l'univers (MJ humain du hub)
        slug, cid = UNIVERSE.split("/")[1], self.hub["campaign_id"]
        self.api("codex", "POST", "/api/v1/universes", tok, json={
            "id": UNIVERSE, "owner_sub": self.hub["admin"], "edition_id": EDITION,
            "name": {"en": "Aria", "fr": "Aria"}, "description": {"en": "A synthetic test universe.", "fr": None}})
        self.api("codex", "POST", f"/api/v1/universes/{slug}/campaigns", tok, json={"campaign_ref": cid})
        self.api("codex", "POST", f"/api/v1/universes/{slug}/service-grants", tok,
                 json={"service_sub": "service/gm-agents", "campaign_ref": cid, "operations": ["read"]})
        ent = {"universe_id": UNIVERSE, "visibility": "players", "tags": ["tavern"],
               "field_visibility": {"name": "players", "body": "players", "tags": "players"}}
        self.api("codex", "POST", f"/api/v1/universes/{slug}/entities", tok, json={
            **ent, "id": "location/rusty-flagon", "type": "location",
            "name": {"en": "The Rusty Flagon", "fr": "Le Flacon rouillé"},
            "body": {"en": "A smoky tavern at the harbor. The innkeeper pours ale for sailors and mercenaries.", "fr": None},
            "data": {"terrain": {"en": "harbor", "fr": None}}})
        self.api("codex", "POST", f"/api/v1/universes/{slug}/entities", tok, json={
            "universe_id": UNIVERSE, "visibility": "gm", "id": "location/hidden-vault", "type": "location",
            "name": {"en": "Smuggler vault", "fr": None},
            "body": {"en": "GM_SECRET: the vault holds the stolen crown.", "fr": None}, "data": {}})
        index = subprocess.run([str(sibling_python("codex")), "-m", "rpg_codex.cli", "index-worker"], capture_output=True,
                               text=True, cwd=str(self.tmp), env=os.environ | self._env("codex", 0))
        if index.returncode != 0:  # sans index, search_lore répond « index_pending »
            raise RuntimeError("codex index-worker: " + (index.stdout + index.stderr)[-500:])
        self.seed |= {"universe": "codex:" + UNIVERSE,  # format du hub (référence inter-services)
                      "location": "location/rusty-flagon", "secret_location": "location/hidden-vault"}

    def _seed_characters(self) -> None:
        """Un PJ (magicien niv. 1, choix valides du catalogue réel) créé PAR son joueur, état initialisé, blessé."""
        import sqlite3

        from tests.support.creation_choices import valid_choices

        snap = httpx.get(self.urls["rules"] + f"/api/v1/editions/{EDITION}/character-mechanics",
                         params={"lang": "en", "version": "1.2.0"}, timeout=30, trust_env=False).json()
        tok = self.user_token("alice", "characters")
        created = self.api("characters", "POST", "/api/v1/characters", tok, json={
            "name": "Elarion", "universe_ref": "codex:" + UNIVERSE, "expected_version": 0,
            "operation_id": str(uuid.uuid4()), "choices": valid_choices(snap, "wizard", "human", "sage")}).json()
        ident = created["id"].split("/")[-1]
        init = self.api("characters", "POST", f"/api/v1/characters/{ident}/state", tok, json={
            "kind": "initialize", "expected_version": created["version"], "operation_id": str(uuid.uuid4())}).json()
        # Aucune API ne rattache un PJ à une campagne (voir docs/integration.md) : comme les tests de rpg-characters,
        # on pose la colonne directement ; sans elle le service refuse toute lecture/écriture à un service (404).
        db = sqlite3.connect(self.tmp / "characters" / "characters.sqlite")
        with db:
            db.execute("UPDATE character SET campaign_ref = ? WHERE id = ?", (self.hub["campaign_id"], created["id"]))
        db.close()
        tok = self.user_token("alice", "characters")  # jeton recalculé : porte maintenant la campagne
        hurt = self.api("characters", "POST", f"/api/v1/characters/{ident}/state", tok, json={
            "kind": "damage", "amount": 3, "expected_version": init["version"], "operation_id": str(uuid.uuid4())}).json()
        self.seed |= {"character_id": ident, "character_name": "Elarion", "hp_after_seed": hurt["state"]["hp_current"]}

    def _seed(self) -> None:
        self._seed_codex()
        self._seed_characters()


class StackUnavailable(Exception):
    """Dépendance externe indisponible (réseau, venv) : le test doit être ignoré, pas échouer."""
