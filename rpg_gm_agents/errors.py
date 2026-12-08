"""Erreurs métier du service, mappées sur les codes communs (conventions §Erreurs)."""
from __future__ import annotations

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from rpg_gm_agents.llm.types import Usage


class GMError(Exception):
    """Erreur sûre : le message ne contient ni secret, ni prompt, ni corps fournisseur."""

    status = 500
    code = "internal_error"

    def __init__(self, message: str = "Internal error", *, reason: str | None = None):
        super().__init__(message)
        self.message = message
        self.reason = reason

    @property
    def details(self) -> list[dict]:
        return [{"code": self.reason}] if self.reason else []


class BudgetExceeded(GMError):
    """Plafond franchi. `scope` (turn|session) et `unit` (tokens|eur) nomment le plafond ; ils sont exposés au joueur
    (message et details). `limit`/`spent` (montants) restent côté service : logs et événement réservé au MJ."""

    status, code = 429, "rate_limited"

    def __init__(self, message: str = "Budget exceeded", *, reason: str = "budget_exceeded", scope: str | None = None,
                 unit: str | None = None, limit: float | None = None, spent: float | None = None):
        super().__init__(message, reason=reason)
        self.scope, self.unit, self.limit, self.spent = scope, unit, limit, spent

    @property
    def details(self) -> list[dict]:
        d: dict = {"code": self.reason}
        if self.scope and self.unit:
            d.update(scope=self.scope, unit=self.unit)
        return [d]


class LLMUnavailable(GMError):
    status, code = 503, "service_unavailable"

    def __init__(self, message: str = "LLM provider unavailable", *, reason: str = "llm_unavailable", retry_after: float | None = None,
                 response_received: bool = False, response_usage: Usage | None = None, response_stage: str = 'unknown'):
        super().__init__(message, reason=reason)
        self.response_received, self.response_usage, self.response_stage = response_received, response_usage, response_stage
        self.retry_after = retry_after  # private retry hint; never exposed in API details


class HandedOver(LLMUnavailable):
    """Relève du fournisseur d'une partie (lot 4, FIP-19) : plus de clé de membre utilisable pour le MJ IA interne ; la
    table a été prévenue et passe la main (MJ humain ou Claude d'un membre). Code stable que la table reconnaît pour
    ne montrer aucune erreur technique ; `reason` garde la cause d'origine (plafond, retrait…)."""

    status, code = 409, "ai_gm_handed_over"

    def __init__(self, reason: str):
        super().__init__("The AI GM handed the game over", reason=reason)


class UpstreamUnavailable(GMError):
    status, code = 503, "service_unavailable"

    def __init__(self, message: str = "Upstream service unavailable", *, reason: str = "upstream_unavailable"):
        super().__init__(message, reason=reason)


class InvalidModelOutput(GMError):
    status, code = 503, "service_unavailable"

    def __init__(self, message: str = "The model returned an invalid output", *, reason: str = "invalid_model_output",
                 response_received: bool = False, response_usage: Usage | None = None, response_stage: str = 'unknown'):
        super().__init__(message, reason=reason)
        # Accounting metadata stays private; public details retain only reason.
        self.response_received, self.response_usage, self.response_stage = response_received, response_usage, response_stage


class ConfigError(GMError):
    status, code = 503, "service_unavailable"

    def __init__(self, message: str = "Service misconfigured", *, reason: str = "misconfigured"):
        super().__init__(message, reason=reason)


class Conflict(GMError):
    status, code = 409, "conflict"


class NotFound(GMError):
    status, code = 404, "not_found"


class Forbidden(GMError):
    status, code = 403, "forbidden"


class Unauthorized(GMError):
    status, code = 401, "unauthorized"


class TooManyRequests(GMError):
    status, code = 429, "rate_limited"


class ValidationFailed(GMError):
    status, code = 422, "validation_error"
