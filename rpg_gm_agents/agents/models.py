"""Modèles de l'arbitre : sortie structurée du LLM (non fiable) et résolution validée (fiable)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

RULE_REF = re.compile(r"rules:(?:section/[a-z0-9]+(?:[_/-][a-z0-9]+)*|[a-z0-9]+(?:[_-][a-z0-9]+)*/[a-z0-9]+(?:[_-][a-z0-9]+)*)\Z")
EFFECT_KINDS = ("damage", "heal", "spend_slot", "add_condition")
MAX_AMOUNT = 1_000_000


@dataclass
class Event:
    event: str
    data: dict[str, Any]
    visibility: str = "all"


class EffectDraft(BaseModel):
    kind: Literal["damage", "heal", "spend_slot", "add_condition"]
    target_kind: Literal["pc", "npc"] = Field(description="pc = player character of the session; npc = anyone else")
    target: str = Field(description="character UUID for a pc, a name for an npc")
    amount: Optional[int] = Field(description="HP amount (damage/heal), positive")
    pool: Optional[Literal["spellcasting", "pact"]] = Field(description="slot pool for spend_slot")
    level: Optional[int] = Field(description="slot level 1..9 for spend_slot")
    condition: Optional[str] = Field(description="rules condition ref (e.g. rules:condition/poisoned)")
    rule_refs: list[str] = Field(description="rules refs justifying this effect, each really consulted")
    note: str


class ArbiterOutput(BaseModel):
    action_type: str = Field(description="attack, spell, save, check, rest, other…")
    mechanical: bool = Field(description="true if a game rule was applied (roll, DC, damage, slot, condition)")
    success: Optional[bool] = Field(description="outcome of the action; null if not applicable or refused")
    summary: str = Field(description="short factual summary of what happened, numbers included")
    roll_ids: list[str] = Field(description="ids of the rolls (r0, r1…) returned by roll_dice that were used")
    rule_refs: list[str] = Field(description="rules refs applied: rules:<type>/<slug> or rules:section/<id>")
    effects: list[EffectDraft]
    refusal: Optional[str] = Field(description="why the action cannot be resolved (missing data, not allowed), else null")


@dataclass
class Effect:
    """Effet validé par le code. `applicable=False` : PNJ/monstre (pas d'état de table en v1)."""

    effect_id: str
    kind: str
    target_kind: str
    target: str
    params: dict[str, Any]
    rule_refs: list[str]
    applicable: bool
    note: str = ""

    def proposed_event(self) -> dict[str, Any]:
        return {"effect_id": self.effect_id, "kind": self.kind, "target_kind": self.target_kind, "target": self.target,
                "params": self.params, "rule_refs": self.rule_refs, "applicable": self.applicable, "note": self.note}


@dataclass
class Resolution:
    action_type: str
    mechanical: bool
    success: Optional[bool]
    summary: str
    rolls: list[Any] = field(default_factory=list)  # Roll : produits par le code uniquement
    citations: list[dict[str, Any]] = field(default_factory=list)
    effects: list[Effect] = field(default_factory=list)
    refused: Optional[str] = None  # code : rule_citation_missing, insufficient_data, …
    dropped: list[str] = field(default_factory=list)  # éléments LLM rejetés par la validation (pour le banc)
