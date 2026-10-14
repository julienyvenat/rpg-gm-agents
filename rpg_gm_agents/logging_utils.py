"""Logs JSON (un événement par ligne), UTC ISO 8601 en `Z`, champs autorisés seulement, stderr."""
from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone

SERVICE = "rpg-gm-agents"
# Liste blanche : aucun header, corps, prompt ou secret ne passe.
ALLOWED = {"request_id", "method", "route", "status", "duration_ms", "session_id", "turn_id", "role", "model",
           "tokens_in", "tokens_out", "cost_eur", "tool", "ok", "code", "upstream", "error_code", "error_type"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        out = {"timestamp": ts, "level": record.levelname.lower(), "service": SERVICE,
               "event": getattr(record, "event", record.name), "message": record.getMessage()}
        fields = getattr(record, "fields", {})
        out.update({k: v for k, v in fields.items() if k in ALLOWED})
        return json.dumps(out, ensure_ascii=False)


def get_logger() -> logging.Logger:
    log = logging.getLogger("rpg_gm_agents")
    if not any(isinstance(h.formatter, JsonFormatter) for h in log.handlers):
        h = logging.StreamHandler(sys.stderr)
        h.setFormatter(JsonFormatter())
        log.addHandler(h)
        log.setLevel(logging.INFO)
        log.propagate = False
        for noisy in ("httpx", "httpx2", "httpcore", "mcp"):  # logs de bibliothèques : pas d'URL ni d'en-têtes
            logging.getLogger(noisy).setLevel(logging.WARNING)
    return log


def log_event(event: str, message: str = "", level: int = logging.INFO, **fields) -> None:
    get_logger().log(level, message or event, extra={"event": event, "fields": fields})
