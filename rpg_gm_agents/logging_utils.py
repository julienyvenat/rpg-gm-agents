"""Logs JSON (un événement par ligne), UTC ISO 8601 en `Z`, stderr, alignés sur les autres services.

Aucun message libre n'est écrit : le message vient d'une table fixe par événement (`MESSAGES`), jamais de
`record.getMessage()`. Les champs passent par une liste blanche. Les enregistrements des bibliothèques (uvicorn, httpx,
mcp…) et tout enregistrement émis hors de `log_event` deviennent `library_event` / « Library event », sans champ.

Chaque ligne porte le contexte de l'action en cours (`request_id`, `session_id`, `user_id`) et passe par un filtre de
motifs de secrets ; les appels httpx sortants portent le `X-Request-ID` de l'action (rpg-platform
`docs/conventions-inter-services.md`, « Contexte d'une action et propagation »). Les lignes écrites sont aussi gardées
dans un anneau en mémoire (`RING`), relevé par le collecteur de la page santé (`rpg_gm_agents/sante.py`).
"""
from __future__ import annotations

import functools
import itertools
import json
import logging
import re
import sys
import threading
import uuid
from collections import deque
from contextvars import ContextVar
from datetime import datetime, timezone

SERVICE = "rpg-gm-agents"
LOGGER_NAME = "rpg_gm_agents"
# Liste blanche : aucun header, corps, prompt ou secret ne passe.
ALLOWED = {"grant", "request_id", "method", "route", "status", "duration_ms", "session_id", "turn_id", "role", "model",
           "tokens_in", "tokens_out", "cost_eur", "tool", "ok", "code", "upstream", "error_code", "error_type", "rows",
           "reason", "scope", "unit", "limit", "spent", "cached", "stage", "job_ids"}
MESSAGES = {
    "http.request": "HTTP request completed",
    "mcp.tool": "MCP invocation completed",
    "claude.tool": "Claude gateway invocation completed",
    "claude.journal_failed": "Claude tool journal entry not delivered to the table",
    "studio_assistant.reply": "Studio assistant reply completed",
    "tool.call": "Tool call completed",
    "turn.failed": "Turn failed",
    "budget.exceeded": "Budget exceeded",
    "llm.response.failed": "LLM response could not be used",
    "combat.start": "Combat start requested",
    "turn.finalize_failed": "Turn finalization failed",
    "memory.compaction_failed": "Memory compaction failed",
    "journal.linking": "Campaign journal linking texts written",
    "media.failed": "Media generation failed",
    "media.refresh_failed": "Media refresh failed",
    "architect.failed": "Architect generation failed",
    "architect.finalize_failed": "Architect finalization failed",
    "architect.portrait_failed": "Architect pregen portrait unavailable",
    "architect.portrait_abandoned": "Architect portrait jobs abandoned after the bounded wait",
    "architect.publish_interrupted": "Architect publication interrupted",
    "translator.rule": "Rule translation processed",
    "preparer.owner": "Scene preparation processed",
    "preparer.fallback_map": "Fallback map could not be stored",
    "preparer.treasure": "Treasure roll of a prepared loot processed",
    "preparer.song": "Song lyrics writing processed",
    "random_table.rolled": "Random table rolled by the AI GM",
    "random_table.refused": "Random table roll refused; nothing was drawn",
    "anticipation.pass": "Upcoming scenes prepared",
    "anticipation.failed": "Upcoming scenes preparation failed",
    "safety.limits_unavailable": "Table limits unavailable; the turn goes on without them",
    "safety.launch_check": "Launch check of the table limits processed",
    "table_guard.correction_check": "Correction check unavailable; the correction is applied",
    "table_guard.rewind": "Last AI GM turn rewound",
    "turn.review": "AI GM turn reviewed before sending",
    "turn.review_failed": "AI GM turn review unavailable; the turn goes on",
    "claude.review": "Claude GM narration reviewed before sending",
    "claude.review_failed": "Claude GM narration review unavailable; the narration goes on",
    "identity.task": "NPC identity task processed",
    "npc.voice": "NPC improvised voice processed",
    "campaign_memory.pass": "Campaign memory pass processed",
    "campaign_memory.next_session": "Next session suggestions step failed",
    "campaign_memory.world_events": "Shared world events step failed",
    "shared_world.propose": "Shared world events were not proposed",
    "shared_world.news": "Shared world news step failed",
    "campaign_memory.transcript": "Campaign memory transcription pass processed",
    "notebook.pass": "Automatic notebook entries processed",
    "db.migrate": "Data migration applied",
    "llm.batch_cancelled": "LLM batch cancelled at its deadline; succeeded requests are billed but not recorded",
    "llm.fallback.capped": "Claude API cap reached; the reactive fake provider answers for the rest of the launch",
    "llm.fallback.api": "Claude API unavailable or rate limited; the reactive fake provider answers for a while",
    "llm.guard.failed": "Claude API caps could not be checked; the reactive fake provider answers",
    "llm.budget.alert": "Claude API monthly budget alert threshold reached",
    "llm.budget.alert_failed": "Claude API budget alert could not be recorded or delivered; retried later",
    "llm.member.settle_failed": "Member provider usage could not be reported to the hub; its estimate stays counted",
    "llm.member.keys_disabled": "AI provider master key not found; members' keys cannot be used by this server",
    "llm.signal_failed": "Provider waiting or retry signal could not be delivered to the turn",
    "llm.member.relief": "Game AI provider relieved by the next one of the host's order, or handed over",
    "llm.member.relief_announce_failed": "Provider relief could not be announced to the table; replayed at next call",
}
LIBRARY_EVENT, LIBRARY_MESSAGE = "library_event", "Library event"
# Montants (euros, plafonds) : écrits sur la sortie du service, jamais dans l'anneau relevé par la page santé (CDC).
AMOUNTS = frozenset({"cost_eur", "spent", "limit"})

# Un dict mutable par action : une valeur liée dans une tâche fille reste visible de la ligne de la requête.
CONTEXT: ContextVar[dict | None] = ContextVar("gm_agents_log_context", default=None)
CONTEXT_FIELDS = ("request_id", "session_id", "user_id")

_SECRET = re.compile(
    r"(?P<pair>(?i:password|passwd|secret|token|api[_-]?key)\\?\"?\s*[=:]\s*\\?\"?)[^\s\"\\&,;}]+"
    r"|(?i:bearer)\s+[\w.~+/=-]+"
    r"|eyJ[\w-]{4,}\.[\w-]{4,}\.[\w-]*"
    r"|sk-(?:ant-|or-)?[\w-]{8,}"
    r"|AIza[\w-]{20,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
    r"|(?P<scheme>://)[^/\s:@\"]+:[^/\s@\"]+@"
    r"|(?P<sig>[?&](?i:sig|signature|x-amz-signature)=)[^&\s\"]+", re.S)
# Mots dont l'absence garantit qu'aucun motif ne peut correspondre : la plupart des lignes évitent l'expression.
_TRIGGERS = ("passw", "secret", "token", "api_key", "api-key", "apikey", "bearer", "eyj", "sk-", "aiza", "private key", "://", "sig=", "signature=")


def redact(text: str) -> str:
    """Filet de sécurité : remplace les formes connues de secrets (clés, jetons, mots de passe, URL signées)."""
    lowered = text.lower()
    if not any(word in lowered for word in _TRIGGERS):
        return text
    def mask(match):
        prefix = match.group("pair") or match.group("scheme") or match.group("sig") or ""
        return prefix + "[redacted]" + ("@" if match.group("scheme") else "")
    return _SECRET.sub(mask, text)


def begin(request_id: str):
    """Ouvre le contexte d'une action (requête HTTP, outil MCP, passage de fond) ; rend le jeton de remise à zéro."""
    return CONTEXT.set({"request_id": request_id})


def bind(**fields) -> None:
    """Ajoute `session_id` / `user_id` à l'action en cours, s'il y en a une."""
    context = CONTEXT.get()
    if context is not None:
        context.update({k: str(v) for k, v in fields.items() if k in CONTEXT_FIELDS and v})


def current_request_id() -> str | None:
    return (CONTEXT.get() or {}).get("request_id") or None


def in_action(fn):
    """Coroutine lancée sans action d'origine (passage périodique, outil MCP stdio) : son propre contexte, UUID neuf."""
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        if current_request_id():
            return await fn(*args, **kwargs)
        token = begin(str(uuid.uuid4()))
        try:
            return await fn(*args, **kwargs)
        finally:
            CONTEXT.reset(token)
    return wrapper


class LogRing:
    """Dernières lignes écrites (déjà filtrées), relevées par le collecteur via `/healthz/journaux` (page santé, lot 1).
    La chaîne finale est gardée telle quelle et décodée seulement à la lecture ; `seq` croît d'une unité par ligne."""

    def __init__(self, size: int = 5000):
        self._lines: deque[tuple[int, str]] = deque(maxlen=size)
        self._seq = 0
        self._lock = threading.Lock()

    def add(self, line: str) -> None:
        with self._lock:
            self._seq += 1
            self._lines.append((self._seq, line))

    def read(self, instance: str, after: int, limit: int) -> str:
        """Corps JSON de `/healthz/journaux`, assemblé par concaténation : aucune ligne n'est décodée ni réencodée
        (le décodage de 5 000 lignes coûtait l'essentiel du surcoût de la collecte)."""
        with self._lock:
            oldest = self._lines[0][0] if self._lines else self._seq + 1
            start = max(0, after + 1 - oldest)  # les numéros de l'anneau se suivent
            picked = list(itertools.islice(self._lines, start, start + limit))
        # Chaque ligne gardée est un objet JSON non vide (`{…}`) : `seq` est inséré en tête.
        lines = ",".join('{"seq":%d,%s' % (seq, line[1:]) for seq, line in picked)
        return '{"instance":%s,"next":%d,"lost":%d,"lines":[%s]}' % (
            json.dumps(instance), picked[-1][0] if picked else after, max(0, oldest - after - 1), lines)


RING = LogRing()
INSTANCE = str(uuid.uuid4())  # identifie le processus : un redémarrage remet `seq` à zéro


def _ring_skips(own: bool, record: logging.LogRecord) -> bool:
    """Accès à `/healthz` (sondes toutes les 10 à 30 s) : écrits sur la sortie, pas gardés dans l'anneau."""
    fields = getattr(record, "fields", None) if own else None
    return (isinstance(fields, dict) and record.event == "http.request"
            and str(fields.get("route", "")).startswith("/healthz"))


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        event = getattr(record, "event", None)
        own = record.name == LOGGER_NAME and isinstance(event, str) and event in MESSAGES
        out = {"timestamp": ts, "level": record.levelname.lower(), "service": SERVICE,
               "event": event if own else LIBRARY_EVENT, "message": MESSAGES[event] if own else LIBRARY_MESSAGE}
        out.update({k: v for k, v in (CONTEXT.get() or {}).items() if v})
        if own:
            fields = getattr(record, "fields", None)
            if isinstance(fields, dict):
                # Un champ de contexte vide passé par l'appelant n'efface pas celui de l'action.
                out.update({k: v for k, v in fields.items() if k in ALLOWED and (v or k not in CONTEXT_FIELDS)})
        line = redact(json.dumps(out, ensure_ascii=False, default=lambda _: None))
        if not getattr(record, "_rpg_ring", False):  # un enregistrement écrit par deux gestionnaires : une seule ligne
            record._rpg_ring = True
            if not _ring_skips(own, record):
                kept = {k: v for k, v in out.items() if k not in AMOUNTS}
                RING.add(line if len(kept) == len(out) else redact(json.dumps(kept, ensure_ascii=False,
                                                                              default=lambda _: None)))
        return line


# Fournisseur tiers (IA, Paperclip) : `extensions={NO_REQUEST_ID: True}` sur l'appel, ou `third_party(client)` pour un
# client construit par un SDK. L'identifiant reste interne.
NO_REQUEST_ID = "rpg_no_request_id"


def third_party(client):
    setattr(client, NO_REQUEST_ID, True)
    return client


def propagate_request_id() -> None:
    """Chaque appel httpx (clients REST, httpx2 du client MCP et du SDK Anthropic) fait pendant une action porte son
    `X-Request-ID`, sauf s'il est déjà posé ou si l'appel s'en retire. Idempotent."""
    import importlib

    for name in ("httpx", "httpx2"):
        try:
            module = importlib.import_module(name)
        except ImportError:
            continue
        for cls in (module.Client, module.AsyncClient):
            send = cls.send
            if getattr(send, "_rpg_gm_agents_request_id", False):
                continue

            def wrapper(self, request, *args, _send=send, **kwargs):
                ident = current_request_id()
                if (ident and "x-request-id" not in request.headers and not request.extensions.get(NO_REQUEST_ID)
                        and not getattr(self, NO_REQUEST_ID, False)):
                    request.headers["X-Request-ID"] = ident
                return _send(self, request, *args, **kwargs)
            wrapper._rpg_gm_agents_request_id = True
            cls.send = wrapper


# Configuration de uvicorn (`rpg-gm-agents serve`) : ses journaux et ceux des bibliothèques passent par ce formateur.
LOG_CONFIG = {
    "version": 1, "disable_existing_loggers": False,
    "formatters": {"json": {"()": JsonFormatter}},
    "handlers": {"stderr": {"class": "logging.StreamHandler", "stream": "ext://sys.stderr", "formatter": "json"}},
    "root": {"level": "WARNING", "handlers": ["stderr"]},
    "loggers": {name: {"handlers": [], "propagate": True, "level": "INFO"}
                for name in ("uvicorn", "uvicorn.error", "uvicorn.access")},
}


def get_logger() -> logging.Logger:
    log = logging.getLogger(LOGGER_NAME)
    if not any(isinstance(h.formatter, JsonFormatter) for h in log.handlers):
        h = logging.StreamHandler(sys.stderr)
        h.setFormatter(JsonFormatter())
        log.addHandler(h)
        log.setLevel(logging.INFO)
        log.propagate = False
        for noisy in ("httpx", "httpx2", "httpcore", "mcp"):  # logs de bibliothèques : pas d'URL ni d'en-têtes
            logging.getLogger(noisy).setLevel(logging.WARNING)
    return log


def log_event(event: str, level: int = logging.INFO, **fields) -> None:
    """`event` : clé de MESSAGES (message fixe) ; seuls les champs de ALLOWED sont écrits."""
    get_logger().log(level, event, extra={"event": event, "fields": fields})
