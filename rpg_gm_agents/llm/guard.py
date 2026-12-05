"""Plafonds du crédit Claude API, bascule sur le faux fournisseur réactif et alertes (CDC Claude API, lot 3).

Avant chaque appel à Claude API, le pire cas de l'appel (réservation du budget de tour) doit tenir sous trois plafonds :
le lancement (dépense de ce processus), le jour UTC et le mois (lignes `anthropic` du suivi des coûts, tous lancements
confondus). Sinon l'appel part au faux fournisseur réactif, sans erreur (CA-8) ; au plafond du lancement, tout le reste du
lancement aussi, aux plafonds du jour et du mois, jusqu'à ce que la dépense comptée y tienne de nouveau. Une panne
ou une limite de débit de l'API bascule de même, pendant une pause de `pause_s` secondes, puis Claude est réessayé.
Chaque bascule est une ligne `llm_fallback` du suivi.

Après chaque appel facturé, la dépense du mois est comparée au budget mensuel : à 50 % puis 80 %, une alerte est
enregistrée (`llm_budget_alert`, une par mois et par seuil) et remise à Julien par une notification Paperclip (CA-9), en
tâche de fond. Une remise échouée est retentée après `pause_s`, au prochain appel. Vérification et réservation sont synchrones : atomiques dans la boucle
asyncio, comme les budgets de session (mono-processus pour la part en vol ; la base fait foi pour le reste).
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping, Optional

import httpx
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from rpg_gm_agents.db import LLMBudgetAlertRow, LLMCostRow
from rpg_gm_agents.errors import ConfigError, LLMUnavailable
from rpg_gm_agents.logging_utils import NO_REQUEST_ID, log_event

CLAUDE = "anthropic"
THRESHOLDS = (50, 80)
API_FAILURES = {"llm_rate_limited": "api_rate_limited", "llm_unavailable": "api_unavailable",
                "llm_batch_failed": "api_unavailable"}
Notify = Callable[[dict[str, Any]], Awaitable[None]]


class ClaudeGuard:
    pause_s = 60.0

    def __init__(self, engine, *, run_budget: float, daily_budget: float, monthly_budget: float,
                 notify: Optional[Notify] = None, currency: str = "USD"):
        self.engine, self.notify, self.currency = engine, notify, currency
        self.run_budget, self.daily_budget, self.monthly_budget = run_budget, daily_budget, monthly_budget
        self.run_spent = 0.0
        self.reserved = 0.0  # pire cas des appels Claude en vol dans ce processus
        self.capped: str | None = None  # plafond du lancement atteint : tout le reste du lancement passe au faux fournisseur
        self._down: tuple[float, str] | None = None  # (fin de la pause, raison) après une panne de l'API
        self._retry_at = 0.0
        self._delivery: asyncio.Task | None = None  # remise des alertes en cours (une seule à la fois)
        self.clock: Callable[[], float] = time.monotonic

    def _spent_since(self, start: datetime) -> float:
        with Session(self.engine) as s:
            total = s.exec(select(func.sum(LLMCostRow.cost)).where(LLMCostRow.provider == CLAUDE,
                                                                   LLMCostRow.created_at >= start)).one()
        return float(total or 0.0)

    def admit(self, held: float) -> str | None:
        """Réserve `held` (pire cas de l'appel) et renvoie None, ou la raison de la bascule."""
        if self.capped:  # plafond du lancement : définitif ; jour et mois sont revus à chaque appel (minuit, nouveau mois)
            return self.capped
        if self._down and self.clock() < self._down[0]:
            return self._down[1]
        self._down = None
        now = datetime.now(timezone.utc)
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        try:
            caps = (("run_cap", self.run_spent, self.run_budget), ("day_cap", self._spent_since(day), self.daily_budget),
                    ("month_cap", self._spent_since(day.replace(day=1)), self.monthly_budget))
        except Exception as error:  # noqa: BLE001 - suivi illisible : on ne dépense pas à l'aveugle
            log_event("llm.guard.failed", logging.WARNING, error_type=type(error).__name__)
            return "guard_unavailable"
        for reason, spent, cap in caps:
            if spent + self.reserved + held > cap:
                if reason == "run_cap":
                    self.capped = reason
                log_event("llm.fallback.capped", logging.WARNING, reason=reason, limit=cap, spent=round(spent, 6))
                return reason
        self.reserved += held
        return None

    def settle(self, held: float, cost: float) -> None:
        """Appel Claude terminé (réussi, échoué ou annulé) : libère la réservation, compte le coût réel du lancement."""
        self.reserved = max(0.0, self.reserved - held)
        self.run_spent += cost

    def api_failed(self, error: BaseException) -> str | None:
        """Panne ou limite de débit de l'API : raison de la bascule (et pause), sinon None (l'erreur remonte)."""
        if not isinstance(error, LLMUnavailable) or error.response_received:
            return None
        reason = API_FAILURES.get(error.reason)
        if reason:
            self._down = (self.clock() + self.pause_s, reason)
            log_event("llm.fallback.api", logging.WARNING, reason=reason)
        return reason

    def check_alerts(self) -> None:
        """Alertes à 50 % et 80 % du budget mensuel : enregistrées tout de suite, remises en tâche de fond (l'appel
        n'attend jamais Paperclip). Ne lève jamais."""
        try:
            month_start = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            month = month_start.strftime("%Y-%m")
            spent = self._spent_since(month_start)
            for threshold in THRESHOLDS:
                if spent < self.monthly_budget * threshold / 100:
                    continue
                with Session(self.engine) as s:
                    if s.get(LLMBudgetAlertRow, (month, threshold)) is not None:
                        continue
                    s.add(LLMBudgetAlertRow(month=month, threshold=threshold, spent=spent, budget=self.monthly_budget))
                    try:
                        s.commit()
                    except IntegrityError:  # un autre lancement vient de l'enregistrer
                        continue
                log_event("llm.budget.alert", logging.WARNING, reason=f"budget_{threshold}", spent=round(spent, 6),
                          limit=self.monthly_budget)
                self._retry_at = 0.0
        except Exception as error:  # noqa: BLE001 - l'appel continue ; le seuil sera revu au prochain appel
            log_event("llm.budget.alert_failed", logging.WARNING, error_type=type(error).__name__)
        if self.notify is None or self.clock() < self._retry_at or (self._delivery and not self._delivery.done()):
            return
        try:
            self._delivery = asyncio.get_running_loop().create_task(self._deliver())
        except RuntimeError:  # hors boucle asyncio : remise au prochain appel
            pass

    async def _deliver(self) -> None:
        """Remet toutes les alertes en attente, quel que soit leur mois ; un échec est retenté après `pause_s`."""
        try:
            with Session(self.engine) as s:
                pending = s.exec(select(LLMBudgetAlertRow).where(LLMBudgetAlertRow.delivered == False)  # noqa: E712
                                 .order_by(LLMBudgetAlertRow.month, LLMBudgetAlertRow.threshold)).all()
                for row in pending:
                    await self.notify({"month": row.month, "threshold": row.threshold, "spent": row.spent,
                                       "budget": row.budget, "currency": self.currency})
                    row.delivered = True
                    s.add(row)
                    s.commit()
        except Exception as error:  # noqa: BLE001 - alerte gardée en base, retentée plus tard
            self._retry_at = self.clock() + self.pause_s
            log_event("llm.budget.alert_failed", logging.WARNING, error_type=type(error).__name__)

    async def drain(self) -> None:
        """Attend la remise en cours (fin d'un lancement, tests)."""
        if self._delivery is not None:
            await asyncio.shield(self._delivery)


class PaperclipNotifier:
    """Remet une alerte à Julien comme les rapports : demande de confirmation `human_only` sur une tâche Paperclip."""

    def __init__(self, base_url: str, api_key: str, issue: str, *, http: httpx.AsyncClient | None = None):
        self._url = f"{base_url.rstrip('/')}/api/issues/{issue}/interactions"
        self._key, self._http = api_key, http

    async def __call__(self, alert: dict[str, Any]) -> None:
        cur, t = alert["currency"], alert["threshold"]
        body = {
            "kind": "request_confirmation", "resolverPolicy": "human_only",
            "idempotencyKey": f"llm-budget-alert:{alert['month']}:{t}",
            "title": f"Crédit Claude API : {t} % du budget de {alert['month']} atteint",
            "payload": {"version": 1, "acceptLabel": "Pris en compte", "rejectLabel": "À revoir",
                        "prompt": f"JDR 4.0 a dépensé {alert['spent']:.2f} {cur} sur {alert['budget']:.2f} {cur} de crédit "
                                  f"Claude API ce mois-ci ({t} %). Les plafonds par lancement et par jour restent actifs ; "
                                  "au budget du mois, les tests basculent sur le faux fournisseur.",
                        "detailsMarkdown": "Détail par test et par agent : `rpg-gm-agents costs`."},
        }
        headers, ext = {"Authorization": f"Bearer {self._key}"}, {NO_REQUEST_ID: True}  # Paperclip : tiers
        if self._http is not None:
            r = await self._http.post(self._url, json=body, headers=headers, extensions=ext)
        else:
            async with httpx.AsyncClient(timeout=10.0) as http:
                r = await http.post(self._url, json=body, headers=headers, extensions=ext)
        if r.status_code != 409:  # 409 : carte déjà posée pour cette clé d'idempotence
            r.raise_for_status()

    def __repr__(self) -> str:
        return "PaperclipNotifier()"


def notifier_from_env(e: Mapping[str, str]) -> PaperclipNotifier | None:
    names = ("LLM_ALERT_PAPERCLIP_URL", "LLM_ALERT_PAPERCLIP_KEY", "LLM_ALERT_PAPERCLIP_ISSUE")
    values = [e.get(n, "").strip() for n in names]
    if not any(values):
        return None
    if not all(values):
        raise ConfigError(f"{', '.join(names)} must be set together", reason="bad_alert_config")
    return PaperclipNotifier(*values)
