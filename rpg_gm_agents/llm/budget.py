"""Plafonds de jetons et de coût (EUR) par tour et par session, avec réservation du pire cas.

La réservation et la vérification sont synchrones (aucun `await`) : atomiques dans une boucle asyncio,
donc des appels concurrents ne peuvent pas dépasser collectivement les plafonds. Coût inconnu : refus.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from rpg_gm_agents.config import Limits, Price
from rpg_gm_agents.errors import BudgetExceeded
from rpg_gm_agents.llm.types import Usage


def cost_eur(price: Price, usage: Usage) -> float:
    return (usage.input_tokens * price.input + usage.output_tokens * price.output) / 1_000_000


@dataclass
class Reservation:
    max_tokens: int  # `max_tokens` autorisé pour l'appel
    est_input: int
    price: Price
    held_tokens: int = 0
    held_eur: float = 0.0
    released: bool = False


@dataclass
class SessionBudget:
    """État de dépense d'une session ; `new_turn()` ouvre un compteur de tour."""

    limits: Limits
    spent_tokens: int = 0
    spent_eur: float = 0.0
    reserved_tokens: int = 0
    reserved_eur: float = 0.0
    committed_tokens: int = field(default=0)  # part déjà persistée en base (voir turns.add_spend)
    committed_eur: float = field(default=0.0)
    _turn: "TurnBudget | None" = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.committed_tokens, self.committed_eur = self.spent_tokens, self.spent_eur  # l'état initial vient de la base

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
    reserved_tokens: int = 0
    reserved_eur: float = 0.0

    @property
    def limits(self) -> Limits:
        return self.session.limits

    def remaining_tokens(self) -> int:
        s = self.session
        return min(self.limits.max_tokens_per_turn - self.tokens - self.reserved_tokens,
                   self.limits.max_tokens_per_session - s.spent_tokens - s.reserved_tokens)

    def remaining_eur(self) -> float:
        s = self.session
        return min(self.limits.max_eur_per_turn - self.eur - self.reserved_eur,
                   self.limits.max_eur_per_session - s.spent_eur - s.reserved_eur)

    def reserve(self, price: Price | None, est_input: int, wanted_output: int) -> Reservation:
        """Réserve le pire cas (entrée estimée + sortie max) ou lève BudgetExceeded.

        La sortie est réduite si besoin plutôt que de refuser quand un appel plus court reste possible.
        """
        if price is None:
            raise BudgetExceeded("Unknown model price: call refused", reason="unknown_price")
        room_tokens = self.remaining_tokens() - est_input
        if room_tokens <= 0:
            raise BudgetExceeded("Token budget exhausted", reason="budget_exceeded")
        out = min(wanted_output, room_tokens)
        room_eur = self.remaining_eur() - est_input * price.input / 1_000_000
        if room_eur <= 0 and (price.input > 0 or price.output > 0):
            raise BudgetExceeded("Cost budget exhausted", reason="budget_exceeded")
        if price.output > 0:
            out = min(out, int(room_eur * 1_000_000 / price.output))
        if out < 1:
            raise BudgetExceeded("Cost budget exhausted", reason="budget_exceeded")
        r = Reservation(out, est_input, price, held_tokens=est_input + out,
                        held_eur=cost_eur(price, Usage(est_input, out)))
        for b in (self, self.session):
            b.reserved_tokens += r.held_tokens
            b.reserved_eur += r.held_eur
        return r

    def _release(self, r: Reservation) -> None:
        if r.released:
            return
        r.released = True
        for b in (self, self.session):
            b.reserved_tokens -= r.held_tokens
            b.reserved_eur -= r.held_eur

    def cancel(self, r: Reservation) -> None:
        """Appel échoué avant toute réponse : rien n'a été consommé que l'on sache mesurer."""
        self._release(r)

    def record(self, r: Reservation, usage: Usage) -> float:
        """Libère la réservation et impute la consommation réelle ; lève si un plafond est franchi."""
        self._release(r)
        c = cost_eur(r.price, usage)
        self.tokens += usage.total
        self.eur += c
        self.session.spent_tokens += usage.total
        self.session.spent_eur += c
        if self.remaining_tokens() < 0 or self.remaining_eur() < -1e-12:
            raise BudgetExceeded("Budget exceeded by the last call", reason="budget_exceeded")
        return c
