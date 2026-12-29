"""Modèles de l'arbitre : sortie structurée du LLM (non fiable) et résolution validée (fiable)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

RULE_REF = re.compile(r"rules:(?:section/[a-z0-9]+(?:[_/-][a-z0-9]+)*|[a-z0-9]+(?:[_-][a-z0-9]+)*/[a-z0-9]+(?:[_-][a-z0-9]+)*)\Z")
EFFECT_KINDS = ("damage", "heal", "spend_slot", "add_condition")
MAX_AMOUNT = 500  # par effet : au-delà de ce que le SRD produit (ex. météores 40d6 ≈ 240)
CONDITION_REF = re.compile(r"(?:rules:)?(condition/[a-z0-9]+(?:[_-][a-z0-9]+)*)\Z")


@dataclass
class Event:
    event: str
    data: dict[str, Any]
    visibility: str = "all"


class EffectDraft(BaseModel):
    kind: Literal["damage", "heal", "spend_slot", "add_condition"]
    target_kind: Literal["pc", "npc"] = Field(description="pc = player character of the session; npc = anyone else")
    target: str = Field(description="character UUID for a pc, a name for an npc")
    roll_ids: list[str] = Field(description="damage/heal: ids of the roll_dice results that make the amount (summed)")
    fraction: Literal["full", "half"] = Field(description="half = half the rolled total, rounded down (successful save)")
    damage_type: Optional[str] = Field(description="damage type (fire, slashing…), informational")
    pool: Optional[Literal["spellcasting", "pact"]] = Field(description="slot pool for spend_slot")
    level: Optional[int] = Field(description="slot level 1..9 for spend_slot")
    condition: Optional[str] = Field(description="condition id (condition/poisoned) for add_condition")
    rule_refs: list[str] = Field(description="rules refs justifying this effect, each really read with get_entity/get_section")
    note: str


class ArbiterOutput(BaseModel):
    action_type: str = Field(description="attack, spell, save, check, rest, other…")
    mechanical: bool = Field(description="true if a game rule was applied (roll, DC, damage, slot, condition)")
    success: Optional[bool] = Field(description="outcome of the action; null if not applicable or refused")
    degree: Optional[str] = Field(default=None, description="degree of success from the rules system's list (e.g. critical_success); null if it has none")
    summary: str = Field(description="short factual summary of what happened, numbers included")
    roll_ids: list[str] = Field(description="ids of the rolls (r0, r1…) returned by roll_dice that were used")
    rule_refs: list[str] = Field(description="rules refs applied: rules:<type>/<slug> or rules:section/<id>")
    effects: list[EffectDraft]
    refusal: Optional[str] = Field(description="why the action cannot be resolved (missing data, not allowed), else null")
    starts_combat: bool = Field(default=False, description="true only if this action begins a fight and the table says none is in progress")
    combatants: list[str] = Field(default_factory=list, description="exact names of the listed NPC/monster tokens that join the fight")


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
    roll_ids: list[str] = field(default_factory=list)
    fraction: str = "full"
    damage_type: Optional[str] = None

    def proposed_event(self) -> dict[str, Any]:
        return {"effect_id": self.effect_id, "kind": self.kind, "target_kind": self.target_kind, "target": self.target,
                "params": self.params, "rule_refs": self.rule_refs, "applicable": self.applicable, "note": self.note,
                "roll_ids": self.roll_ids, "fraction": self.fraction, "damage_type": self.damage_type}


@dataclass
class Resolution:
    action_type: str
    mechanical: bool
    success: Optional[bool]
    summary: str
    degree: Optional[str] = None  # degré de réussite lu dans le module de la partie (Systèmes de règles multiples, SR-3)
    rolls: list[Any] = field(default_factory=list)  # Roll : produits par le code uniquement
    citations: list[dict[str, Any]] = field(default_factory=list)
    effects: list[Effect] = field(default_factory=list)
    refused: Optional[str] = None  # code : rule_citation_missing, insufficient_data, …
    dropped: list[str] = field(default_factory=list)  # éléments LLM rejetés par la validation (pour le banc)
    starts_combat: bool = False  # déclaration du modèle (non fiable) : le moteur décide et la table tire les initiatives
    combatants: list[str] = field(default_factory=list)  # noms de PNJ déclarés, à résoudre contre les vrais jetons de la table
    combat: Optional[dict[str, Any]] = None  # résultat de la tentative du moteur : {started, ...} (rempli par TurnService)

    @property
    def suspect(self) -> bool:
        """Des effets annoncés par le modèle ont été rejetés : le résumé peut mentionner des dégâts non retenus."""
        return any(d.startswith("effect:") for d in self.dropped)
