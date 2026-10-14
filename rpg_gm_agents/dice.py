"""Dés locaux (D5) : jets journalisés, graine secrète, reproductibles par (graine, tour, index de jet)."""
from __future__ import annotations

import random
import re
from dataclasses import dataclass, field
from typing import Any

from rpg_gm_agents.errors import ValidationFailed

EXPR = re.compile(r"([0-9]{1,3})d([0-9]{1,4})([+-][0-9]{1,4})?(?: (adv|dis))?")
MAX_DICE, MAX_SIDES, MAX_ROLLS_PER_TURN = 100, 1000, 10


@dataclass(frozen=True)
class Roll:
    roll_id: str
    expression: str
    dice: list[int]  # tous les dés tirés (deux d20 en avantage/désavantage)
    kept: list[int]
    modifier: int
    total: int
    reason: str
    mode: str = "normal"  # normal | adv | dis
    natural: int | None = None  # valeur du d20 retenu (1d20 seulement)
    crit: str | None = None  # "crit" (20 naturel) | "fumble" (1 naturel) | None

    def event_data(self) -> dict[str, Any]:
        return {"roll_id": self.roll_id, "expression": self.expression, "dice": self.dice, "kept": self.kept,
                "modifier": self.modifier, "total": self.total, "reason": self.reason, "mode": self.mode,
                "natural": self.natural, "crit": self.crit}


@dataclass
class DiceRoller:
    """`seed` est secrète : elle n'apparaît ni dans les rolls, ni dans les événements, ni dans repr()."""

    seed: str = field(repr=False)
    turn_seq: int = 0
    rolls: list[Roll] = field(default_factory=list)

    def roll(self, expression: str, reason: str = "") -> Roll:
        """Un jet par raison : pas de relance pour « choisir le meilleur » ; au plus MAX_ROLLS_PER_TURN par tour."""
        reason = (reason or "").strip()
        if not reason:
            raise ValidationFailed("A roll needs a reason", reason="roll_reason_required")
        if len(self.rolls) >= MAX_ROLLS_PER_TURN:
            raise ValidationFailed("Too many rolls this turn", reason="too_many_rolls")
        if any(r.reason == reason[:200] for r in self.rolls):
            raise ValidationFailed("This roll was already made", reason="duplicate_roll_reason")
        m = EXPR.fullmatch((expression or "").strip().lower())
        if not m:
            raise ValidationFailed("Invalid dice expression", reason="invalid_dice_expression")
        n, sides, mod, adv = int(m[1]), int(m[2]), int(m[3] or 0), m[4]
        if not (1 <= n <= MAX_DICE and 2 <= sides <= MAX_SIDES) or (adv and (n, sides) != (1, 20)):
            raise ValidationFailed("Invalid dice expression", reason="invalid_dice_expression")
        idx = len(self.rolls)
        rng = random.Random(f"{self.seed}:{self.turn_seq}:{idx}")
        dice = [rng.randint(1, sides) for _ in range(2 if adv else n)]
        kept = [max(dice) if adv == "adv" else min(dice)] if adv else list(dice)
        natural = kept[0] if (n, sides) == (1, 20) else None
        crit = {20: "crit", 1: "fumble"}.get(natural) if natural else None
        r = Roll(f"r{idx}", f"{n}d{sides}{mod:+d}" if mod else f"{n}d{sides}", dice, kept, mod, sum(kept) + mod,
                 reason[:200], adv and ("adv" if adv == "adv" else "dis") or "normal", natural, crit)
        self.rolls.append(r)
        return r

    def next_turn(self, turn_seq: int) -> None:
        self.turn_seq, self.rolls = turn_seq, []
