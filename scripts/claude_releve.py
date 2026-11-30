#!/usr/bin/env python3
"""Claude de relève (CDC Claude comme MJ IA, lot 5 : CM-21 ; décision du 25/11/2026).

Un script externe ne peut pas écrire dans une conversation de l'application Claude. Le membre qui accepte d'être dans
l'ordre de relève lance donc ce script sur SON ordinateur : il surveille la table par la passerelle MCP (avec le jeton
personnel du membre, émis par le hub) et, quand l'hôte ou la relève automatique confie la partie au Claude de ce membre
sans que personne ne la mène, il lance **Claude Code en arrière-plan** avec la consigne du MJ principal, le résumé et
l'état courant (CM-10). Claude Code prend alors la boucle d'attente (gm_wait_for_event) et mène la partie.

Utilisation (voir docs/guide-connecter-claude-mj.md) :

    export RPG_CLAUDE_TOKEN=rpgcp_…   # jeton personnel du hub, jamais en argument ni dans un fichier partagé
    python3 claude_releve.py --gateway https://gm-agents.example/claude/mcp --campaign campaign/<id>

Bibliothèque standard seulement ; Claude Code (`claude`) doit être installé et connecté à l'abonnement du membre.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

TOKEN_ENV = "RPG_CLAUDE_TOKEN"
SERVER = "rpg"  # nom du connecteur pour Claude Code : ses outils s'appellent mcp__rpg__<outil>
TEXT_MAX = 6000


class GatewayError(RuntimeError):
    pass


class Gateway:
    """Client JSON-RPC minimal de la passerelle (mode sans état : chaque requête se suffit)."""

    def __init__(self, url: str, token: str, post: Callable[[str, dict, dict], dict] | None = None):
        self.url, self.token, self.n = url, token, 0
        self.post = post or self._post

    def _post(self, url: str, headers: dict, body: dict) -> dict:
        request = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - URL https donnée par le membre
                return json.loads(response.read(1_000_000))
        except (urllib.error.URLError, ValueError, TimeoutError) as exc:
            raise GatewayError(f"passerelle injoignable : {exc}") from None

    def rpc(self, method: str, params: dict) -> dict:
        self.n += 1
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        answer = self.post(self.url, headers, {"jsonrpc": "2.0", "id": self.n, "method": method, "params": params})
        if "error" in answer:
            raise GatewayError(str(answer["error"].get("message", "erreur")))
        return answer["result"]

    def tool(self, name: str, **arguments: Any) -> dict:
        result = self.rpc("tools/call", {"name": name, "arguments": arguments})
        payload = result.get("structuredContent") or {}
        if result.get("isError"):
            raise GatewayError((payload.get("error") or {}).get("code", "refusé"))
        return payload

    def resource(self, uri: str) -> str:
        return self.rpc("resources/read", {"uri": uri})["contents"][0]["text"]


def awaited(tables: list[dict], idle_after: float, handed: set[str] = frozenset()) -> dict | None:
    """La table où ce Claude est principal et que personne ne mène (aucun appel d'attente ouvert) : elle vient de lui être
    confiée (`handed`), ou son principal se tait depuis `idle_after` s (le script démarre après la désignation, ou
    Claude Code s'est arrêté)."""
    for table in tables:
        if table.get("role") == "principal" and table.get("status") == "active" and not table.get("connected"):
            idle = table.get("idle_s")
            if table["session_id"] in handed or idle is None or idle >= idle_after:
                return table
    return None


def short(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= TEXT_MAX else text[:TEXT_MAX] + "…"


def prompt(consigne: str, campaign: str, summary: dict, state: dict, lang: str) -> str:
    """Ce que reçoit le Claude de relève : la consigne du MJ principal, puis le fil (résumé) et l'état courant (CM-10)."""
    if lang == "en":
        head = (f"You are taking over as lead GM of campaign {campaign}: the previous GM stopped answering. "
                "Follow these instructions, re-read gm_current_state if needed, then call gm_wait_for_event in a loop.")
        return f"{head}\n\n{consigne}\n\n## Session summary\n{short(summary)}\n\n## Current state\n{short(state)}\n"
    head = (f"Vous prenez la relève comme MJ principal de la campagne {campaign} : le MJ précédent ne répondait plus. "
            "Suivez cette consigne, relisez gm_current_state au besoin, puis appelez gm_wait_for_event en boucle.")
    return f"{head}\n\n{consigne}\n\n## Résumé de la session\n{short(summary)}\n\n## État courant\n{short(state)}\n"


def launch_claude(text: str, gateway_url: str, token: str, claude: str) -> subprocess.Popen:
    """Claude Code en arrière-plan (sans interface), connecté à la passerelle comme seul serveur MCP du membre.

    La configuration MCP porte le jeton : fichier temporaire lisible du seul membre, effacé quand Claude Code s'arrête.
    La consigne (résumé et état compris, donc des secrets du MJ) passe par l'entrée standard, jamais en argument visible
    des autres utilisateurs de la machine (`ps`).
    """
    config = {"mcpServers": {SERVER: {"type": "http", "url": gateway_url, "headers": {"Authorization": f"Bearer {token}"}}}}
    handle, path = tempfile.mkstemp(prefix="rpg-releve-", suffix=".json")
    with os.fdopen(handle, "w") as out:
        json.dump(config, out)
    os.chmod(path, 0o600)
    process = subprocess.Popen([claude, "-p", "--mcp-config", path, "--strict-mcp-config", "--allowedTools",
                                f"mcp__{SERVER}"], stdin=subprocess.PIPE, start_new_session=True)
    try:
        process.stdin.write(text.encode())
        process.stdin.close()
    except BrokenPipeError:
        pass
    process.config_path = path  # type: ignore[attr-defined]
    return process


@dataclass
class Watcher:
    gateway: Gateway
    campaign: str
    launch: Callable[[str], Any]  # texte de la consigne → processus (poll(), terminate())
    lang: str = "fr"
    idle_after: float = 90.0
    cooldown: float = 300.0
    clock: Callable[[], float] = time.monotonic
    log: Callable[[str], None] = lambda line: print(line, file=sys.stderr, flush=True)
    child: Any = None
    last_launch: float | None = None
    launches: list = field(default_factory=list)
    leading: set | None = None  # tables où ce Claude était principal au passage précédent (None : premier passage)

    def running(self) -> bool:
        if self.child is not None and self.child.poll() is not None:
            path = getattr(self.child, "config_path", None)
            if path:
                with contextlib.suppress(OSError):
                    os.remove(path)
            self.log("Claude Code s'est arrêté.")
            self.child = None
        return self.child is not None

    def step(self) -> bool:
        """Un passage : rend vrai quand un Claude de relève vient d'être lancé."""
        tables = self.gateway.tool("gm_my_tables", campaign_ref=self.campaign, lang=self.lang).get("tables") or []
        leading = {t["session_id"] for t in tables if t.get("role") == "principal"}
        if self.running():
            if self.launches and self.launches[-1] not in leading:
                self.log("La main est passée à un autre MJ : arrêt de Claude Code.")
                self.stop()
            self.leading = leading
            return False
        handed = leading - self.leading if self.leading is not None else set()  # confiée depuis le passage précédent
        self.leading = leading
        table = awaited(tables, self.idle_after, handed)
        if table is None:
            return False
        if self.last_launch is not None and self.clock() - self.last_launch < self.cooldown:
            return False  # pas de relance en rafale si Claude Code s'arrête aussitôt (limite d'usage)
        consigne = self.gateway.resource(f"rpg://consignes/mj-principal/{self.lang}")
        summary = self.gateway.tool("gm_session_summary", campaign_ref=self.campaign, lang=self.lang)
        state = self.gateway.tool("gm_current_state", campaign_ref=self.campaign, lang=self.lang)
        self.child = self.launch(prompt(consigne, self.campaign, summary, state, self.lang))
        self.last_launch = self.clock()
        self.launches.append(table["session_id"])
        self.log(f"Relève : Claude Code lancé pour la table {table['session_id']}.")
        return True

    def stop(self) -> None:
        """Arrête Claude Code et attend sa fin, pour effacer aussitôt la configuration qui porte le jeton."""
        if self.child is not None and self.child.poll() is None:
            self.child.terminate()
            try:
                self.child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait(timeout=10)
        self.running()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Claude de relève : lance Claude Code quand la partie lui est confiée.")
    parser.add_argument("--gateway", required=True, help="adresse du connecteur, https://…/claude/mcp")
    parser.add_argument("--campaign", required=True, help="campagne, campaign/<id> (list_my_campaigns)")
    parser.add_argument("--lang", choices=("fr", "en"), default="fr")
    parser.add_argument("--interval", type=float, default=20.0, help="secondes entre deux regards sur la table")
    parser.add_argument("--idle", type=float, default=90.0, help="silence du MJ principal avant de lancer Claude Code")
    parser.add_argument("--cooldown", type=float, default=300.0, help="délai minimal entre deux lancements")
    parser.add_argument("--claude", default="claude", help="commande Claude Code")
    args = parser.parse_args(argv)
    token = os.environ.get(TOKEN_ENV, "")
    if not token:
        parser.error(f"définissez {TOKEN_ENV} (jeton personnel du hub)")
    if not args.gateway.startswith("https://") and not args.gateway.startswith(("http://localhost", "http://127.0.0.1")):
        parser.error("--gateway doit être une adresse https")
    watcher = Watcher(Gateway(args.gateway, token), args.campaign,
                      lambda text: launch_claude(text, args.gateway, token, args.claude),
                      lang=args.lang, idle_after=args.idle, cooldown=args.cooldown)
    watcher.log(f"Surveillance de {args.campaign} toutes les {args.interval:.0f} s. Ctrl-C pour arrêter.")

    def interrupted(signum, frame):
        raise KeyboardInterrupt
    for name in ("SIGTERM", "SIGHUP"):  # terminal fermé ou arrêt demandé : Claude Code arrêté, config effacée
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), interrupted)
    try:
        while True:
            try:
                watcher.step()
            except GatewayError as exc:
                watcher.log(f"Passerelle : {exc} (nouvel essai dans {args.interval:.0f} s)")
            time.sleep(args.interval)
    except KeyboardInterrupt:
        watcher.stop()
        return 0


if __name__ == "__main__":
    sys.exit(main())
