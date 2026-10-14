"""Plafonds de jetons et de coût (EUR) par tour et par session. Coût inconnu : refus."""
from __future__ import annotations

from dataclasses import dataclass, field

from rpg_gm_agents.config import Limits, Price
from rpg_gm_agents.errors import BudgetExceeded
from rpg_gm_agents.llm.types import Usage


def cost_eur(price: Price, usage: Usage) -> float:
    return (usage.input_tokens * price.input + usage.output_tokens * price.output) / 1_000_000


@dataclass
class SessionBudget:
    """État de dépense d'une session ; `new_turn()` ouvre un compteur de tour."""

    limits: Limits
    spent_tokens: int = 0
    spent_eur: float = 0.0
    _turn: "TurnBudget | None" = field(default=None, repr=False)

    def new_turn(self) -> "TurnBudget":
        self._turn = TurnBudget(self)
        return self._turn

    @property
    def turn(self) -> "TurnBudget":
        return self._turn or self.new_turn()


@dataclass
class TurnBudget:
    session: SessionBudget
    tokens: int = 0
    eur: float = 0.0

    @property
    def limits(self) -> Limits:
        return self.session.limits

    def remaining_tokens(self) -> int:
        return min(self.limits.max_tokens_per_turn - self.tokens,
                   self.limits.max_tokens_per_session - self.session.spent_tokens)

    def remaining_eur(self) -> float:
        return min(self.limits.max_eur_per_turn - self.eur,
                   self.limits.max_eur_per_session - self.session.spent_eur)

    def authorize(self, price: Price | None, est_input: int, wanted_output: int) -> int:
        """Retourne le `max_tokens` autorisé pour l'appel, ou lève BudgetExceeded.

        Le pire cas (entrée estimée + sortie max) doit tenir dans les deux plafonds ; la sortie est
        réduite si besoin plutôt que de refuser quand un appel plus court reste possible.
        """
        if price is None:
            raise BudgetExceeded("Unknown model price: call refused", reason="unknown_price")
        room_tokens = self.remaining_tokens() - est_input
        if room_tokens <= 0:
            raise BudgetExceeded("Token budget exhausted", reason="budget_exceeded")
        out = min(wanted_output, room_tokens)
        room_eur = self.remaining_eur() - est_input * price.input / 1_000_000
        if room_eur <= 0:
            raise BudgetExceeded("Cost budget exhausted", reason="budget_exceeded")
        if price.output > 0:
            out = min(out, int(room_eur * 1_000_000 / price.output))
        if out < 1:
            raise BudgetExceeded("Cost budget exhausted", reason="budget_exceeded")
        return out

    def record(self, price: Price, usage: Usage) -> float:
        c = cost_eur(price, usage)
        self.tokens += usage.total
        self.eur += c
        self.session.spent_tokens += usage.total
        self.session.spent_eur += c
        return c
