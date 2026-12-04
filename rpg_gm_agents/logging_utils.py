"""Logs JSON (un événement par ligne), UTC ISO 8601 en `Z`, stderr, alignés sur les autres services.

Aucun message libre n'est écrit : le message vient d'une table fixe par événement (`MESSAGES`), jamais de
`record.getMessage()`. Les champs passent par une liste blanche. Les enregistrements des bibliothèques (uvicorn, httpx,
mcp…) et tout enregistrement émis hors de `log_event` deviennent `library_event` / « Library event », sans champ.
"""
from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone

SERVICE = "rpg-gm-agents"
LOGGER_NAME = "rpg_gm_agents"
# Liste blanche : aucun header, corps, prompt ou secret ne passe.
ALLOWED = {"grant", "request_id", "method", "route", "status", "duration_ms", "session_id", "turn_id", "role", "model",
           "tokens_in", "tokens_out", "cost_eur", "tool", "ok", "code", "upstream", "error_code", "error_type", "rows",
           "reason", "scope", "unit", "limit", "spent", "cached"}
MESSAGES = {
    "http.request": "HTTP request completed",
    "mcp.tool": "MCP invocation completed",
    "claude.tool": "Claude gateway invocation completed",
    "claude.journal_failed": "Claude tool journal entry not delivered to the table",
    "tool.call": "Tool call completed",
    "turn.failed": "Turn failed",
    "budget.exceeded": "Budget exceeded",
    "llm.response.failed": "LLM response could not be used",
    "combat.start": "Combat start requested",
    "turn.finalize_failed": "Turn finalization failed",
    "memory.compaction_failed": "Memory compaction failed",
    "media.failed": "Media generation failed",
    "media.refresh_failed": "Media refresh failed",
    "architect.failed": "Architect generation failed",
    "architect.finalize_failed": "Architect finalization failed",
    "translator.rule": "Rule translation processed",
    "preparer.owner": "Scene preparation processed",
    "identity.task": "NPC identity task processed",
    "npc.voice": "NPC improvised voice processed",
    "campaign_memory.pass": "Campaign memory pass processed",
    "campaign_memory.next_session": "Next session suggestions step failed",
    "db.migrate": "Data migration applied",
    "llm.batch_cancelled": "LLM batch cancelled at its deadline; succeeded requests are billed but not recorded",
    "llm.fallback.capped": "Claude API cap reached; the reactive fake provider answers for the rest of the launch",
    "llm.fallback.api": "Claude API unavailable or rate limited; the reactive fake provider answers for a while",
    "llm.guard.failed": "Claude API caps could not be checked; the reactive fake provider answers",
    "llm.budget.alert": "Claude API monthly budget alert threshold reached",
    "llm.budget.alert_failed": "Claude API budget alert could not be recorded or delivered; retried later",
    "llm.member.settle_failed": "Member provider usage could not be reported to the hub; its estimate stays counted",
    "llm.member.keys_disabled": "AI provider master key not found; members' keys cannot be used by this server",
}
LIBRARY_EVENT, LIBRARY_MESSAGE = "library_event", "Library event"


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        event = getattr(record, "event", None)
        own = record.name == LOGGER_NAME and isinstance(event, str) and event in MESSAGES
        out = {"timestamp": ts, "level": record.levelname.lower(), "service": SERVICE,
               "event": event if own else LIBRARY_EVENT, "message": MESSAGES[event] if own else LIBRARY_MESSAGE}
        if own:
            fields = getattr(record, "fields", None)
            if isinstance(fields, dict):
                out.update({k: v for k, v in fields.items() if k in ALLOWED})
        return json.dumps(out, ensure_ascii=False, default=lambda _: None)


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
