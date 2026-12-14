"""Plafonds de jetons et de coût (EUR) par tour et par session, avec réservation du pire cas.

La réservation et la vérification sont synchrones (aucun `await`) : atomiques dans une boucle asyncio,
donc des appels concurrents ne peuvent pas dépasser collectivement les plafonds. Coût inconnu : refus.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from rpg_gm_agents.config import Limits, Price
from rpg_gm_agents.errors import BudgetExceeded
from rpg_gm_agents.llm.types import Usage


def cost_eur(price: Price, usage: Usage) -> float:
    """Coût dans l'unité de LLM_PRICES (EUR par défaut, voir LLM_COST_CURRENCY)."""
    cost = (usage.input_tokens * price.input + usage.cache_read_tokens * price.read
            + usage.cache_write_tokens * price.write + usage.output_tokens * price.output) / 1_000_000
    return cost / 2 if usage.batch else cost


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
    demo: bool = False  # partie de démo du hub : le faux fournisseur réactif la joue (voir rpg_gm_agents/demo.py)
    _turn: "TurnBudget | None" = field(default=None, repr=False)
    session_id: str | None = None  # séance de gm-agents : son fournisseur peut être celui d'un membre (llm/members.py)

    def __post_init__(self) -> None:
        self.committed_tokens, self.committed_eur = self.spent_tokens, self.spent_eur  # l'état initial vient de la base

    def new_turn(self) -> "TurnBudget":
        self._turn = TurnBudget(self)
        return self._turn

    def open_turn(self) -> "TurnBudget":
        """Compteur de tour indépendant (sans toucher à `_turn`) : sûr quand le SessionBudget est partagé."""
        return TurnBudget(self)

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
    authorize: Any = field(default=None,repr=False)
    models: dict[str, str] | None = None  # immutable selection for this operation, never shared across sessions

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

    def _binding(self, unit: str) -> BudgetExceeded:
        """Le plafond le plus proche d'être franchi pour `unit` (jetons ou euros) : celui qui bloque l'appel."""
        s, lim = self.session, self.limits
        if unit == "tokens":
            caps = {"turn": (lim.max_tokens_per_turn, self.tokens + self.reserved_tokens),
                    "session": (lim.max_tokens_per_session, s.spent_tokens + s.reserved_tokens)}
        else:
            caps = {"turn": (lim.max_eur_per_turn, self.eur + self.reserved_eur),
                    "session": (lim.max_eur_per_session, s.spent_eur + s.reserved_eur)}
        scope = min(caps, key=lambda k: caps[k][0] - caps[k][1])
        limit, spent = caps[scope]
        label = "token" if unit == "tokens" else "cost"
        return BudgetExceeded(f"{scope.capitalize()} {label} budget exhausted", scope=scope, unit=unit, limit=limit,
                              spent=spent)

    def reserve(self, price: Price | None, est_input: int, wanted_output: int) -> Reservation:
        """Réserve le pire cas (entrée estimée + sortie max) ou lève BudgetExceeded.

        La sortie est réduite si besoin plutôt que de refuser quand un appel plus court reste possible.
        """
        if price is None:
            raise BudgetExceeded("Unknown model price: call refused", reason="unknown_price")
        room_tokens = self.remaining_tokens() - est_input
        if room_tokens <= 0:
            raise self._binding("tokens")
        out = min(wanted_output, room_tokens)
        # L'entrée est réservée au pire tarif : une écriture complète dans le cache coûte plus qu'une entrée simple.
        room_eur = self.remaining_eur() - est_input * price.worst_input / 1_000_000
        if room_eur <= 0 and (price.input > 0 or price.output > 0):
            raise self._binding("eur")
        if price.output > 0:
            out = min(out, int(room_eur * 1_000_000 / price.output))
        if out < 1:
            raise self._binding("eur")
        r = Reservation(out, est_input, price, held_tokens=est_input + out,
                        held_eur=(est_input * price.worst_input + out * price.output) / 1_000_000)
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

    def record_cancelled(self, r: Reservation) -> None:
        """Appel annulé en vol : on impute au minimum l'entrée estimée (jamais zéro), sans lever."""
        self._release(r)
        usage = Usage(r.est_input, 0)
        c = cost_eur(r.price, usage)
        self.tokens += usage.total
        self.eur += c
        self.session.spent_tokens += usage.total
        self.session.spent_eur += c

    def record(self, r: Reservation, usage: Usage) -> float:
        """Libère la réservation et impute la consommation réelle ; lève si un plafond est franchi."""
        self._release(r)
        c = cost_eur(r.price, usage)
        self.tokens += usage.total
        self.eur += c
        self.session.spent_tokens += usage.total
        self.session.spent_eur += c
        if self.remaining_tokens() < 0:
            raise self._binding("tokens")
        if self.remaining_eur() < -1e-12:
            raise self._binding("eur")
        return c


class SessionBudgets:
    """SessionBudget PARTAGÉ par session dans le processus : tours, consultations, médias et générations réservent le pire
    cas sur le même objet (atomique dans la boucle asyncio) ; un plafond ne peut donc pas être contourné en concurrence.
    Mono-processus (documenté, comme le verrou de tours)."""

    def __init__(self, max_entries: int = 512):
        from collections import OrderedDict
        self._d: "OrderedDict[str, SessionBudget]" = OrderedDict()
        self._max = max_entries

    def get(self, session_id: str, limits: Limits, spent_tokens: int, spent_eur: float, *,
            demo: bool = False) -> SessionBudget:
        sb = self._d.get(session_id)
        if sb is None:
            sb = SessionBudget(limits, spent_tokens=spent_tokens, spent_eur=spent_eur, session_id=session_id)
            self._d[session_id] = sb
            while len(self._d) > self._max:
                key = next(iter(self._d))
                if self._d[key].reserved_tokens > 0:  # en cours d'utilisation : on ne l'évince pas
                    self._d.move_to_end(key)
                    break
                self._d.pop(key)
        else:
            self._d.move_to_end(session_id)
        sb.demo = demo
        return sb
