"""Système de règles de la partie (CDC « Systèmes de règles multiples », SR-1 et SR-3) : le MJ IA suit le module de l'édition.

Rien de propre à un système n'est écrit dans les consignes de l'arbitre ni du narrateur : le code lit le module de
l'édition de la partie dans rpg-rules (`get_rules_module`, facettes `resolution` et `action_economy`) une fois par tour,
en tire un bloc « SYSTÈME DE RÈGLES » ajouté aux consignes, et refuse un mode de jet (` adv`, ` dis`) que le module ne
déclare pas. La lecture de la facette `resolution` est citable (`rules:module/resolution`) : l'échelle des difficultés
y est, y compris pour un système sans section de règles sur les difficultés.
"""
from __future__ import annotations

import json
from typing import Any

from rpg_gm_agents.errors import UpstreamUnavailable, ValidationFailed
from rpg_gm_agents.mcp_clients.registry import ENGINE

FACETS = ("resolution", "action_economy")
MODULE_REF = "rules:module/resolution"
# suffixe d'expression de dés -> mode du module (vocabulaire du contrat de résolution de rpg-rules)
MODES = {"adv": "advantage", "dis": "disadvantage"}
SUCCESS_RULE = {"total_at_least_target": "réussite si total ≥ cible"}
TIMING = {"own_turn": "à son tour", "any_time": "à tout moment"}


async def load(registry, ctx) -> dict[str, Any]:
    """Facettes du module de l'édition, lues une fois par contexte (tour) : {facette: enveloppe | None}.

    Une facette absente (édition texte seul, facette `null`) vaut None ; rpg-rules injoignable lève UpstreamUnavailable."""
    if ctx.rules_system is not None:
        return ctx.rules_system
    loaded: dict[str, Any] = {}
    for facet in FACETS:
        res = await registry.call(ENGINE, "get_rules_module", {"facet": facet}, ctx)
        if not res.ok and res.error_code != "not_found":
            raise UpstreamUnavailable("Rules module unavailable", reason=res.error_code or "rules_module_unavailable")
        loaded[facet] = res.data if res.ok and isinstance(res.data.get("data"), dict) else None
    ctx.rules_system = loaded
    return loaded


def _facet(module: dict[str, Any] | None, facet: str) -> dict[str, Any]:
    env = (module or {}).get(facet) or {}
    return env.get("data") or {}


def kernel(module: dict[str, Any] | None) -> dict[str, Any]:
    return (_facet(module, "resolution").get("data") or {}).get("kernel") or {}


def degrees(module: dict[str, Any] | None) -> list[str]:
    return [d for d in kernel(module).get("degrees") or [] if isinstance(d, str)]


def label(module: dict[str, Any] | None, key: str) -> str:
    labels = (_facet(module, "resolution").get("data") or {}).get("labels") or {}
    value = labels.get(key)
    return value if isinstance(value, str) else key


def check_mode(module: dict[str, Any] | None, expression: Any) -> None:
    """Un jet ` adv` / ` dis` n'existe que si le module déclare ce mode ; sans module lisible, seul le jet normal passe."""
    suffix = str(expression or "").strip().lower().rsplit(" ", 1)
    mode = MODES.get(suffix[-1]) if len(suffix) == 2 else None
    if mode is not None and mode not in (kernel(module).get("modes") or {}):
        raise ValidationFailed(f"The rules system of this game has no {mode} roll mode", reason="roll_mode_not_in_rules")


def module_meta(module: dict[str, Any] | None) -> dict[str, Any]:
    """Licence et attribution de la lecture de la facette `resolution` (citation `rules:module/resolution`)."""
    env = (module or {}).get("resolution") or {}
    return {k: env[k] for k in ("license", "attribution") if k in env}


def _pairs(values: dict[str, Any], module) -> str:
    return ", ".join(f"{k} ({label(module, k)})" for k in values)


def brief(module: dict[str, Any] | None) -> str:
    """Bloc de consignes tiré du module : dés, modes, degrés, résultats naturels, difficultés, économie d'action.

    Ne contient que ce que le module renvoie ; une facette absente le dit au lieu de retomber sur un autre système."""
    res = _facet(module, "resolution")
    meta = res.get("module") or {}
    head = (f"SYSTÈME DE RÈGLES DE LA PARTIE — module {meta.get('id', '?')} v{meta.get('version', '?')}, lu dans rpg-rules "
            f"(citable : {MODULE_REF}). Il prime sur tes connaissances générales d'autres jeux.")
    data = res.get("data") or {}
    k = data.get("kernel") or {}
    if not k:
        return head + ("\n- Ce système ne fournit aucune règle de résolution : pas de jet de test ni de difficulté ; "
                       "résous seulement ce que les règles lues permettent, sinon refuse (`refusal`).")
    lines = [head]
    dice = k.get("dice") or {}
    if dice:
        lines.append(f"- Dé de test : {dice.get('count', 1)}d{dice.get('faces')}.")
    modes = k.get("modes") or {}
    suffixes = [f"{m} ({label(module, m)}) : suffixe ' {s}' dans roll_dice" for s, m in MODES.items() if m in modes]
    lines.append("- Modes de jet : " + ("normal ; " + " ; ".join(suffixes) + ". N'en applique un que si une règle lue ou "
                                        "un état de la fiche/cible l'impose." if suffixes else
                                        "normal seulement : aucun autre mode n'existe (pas de second dé gardé)."))
    tests = data.get("tests") or {}
    if tests:
        lines.append("- Tests et leur cible : " + ", ".join(f"{t} ({label(module, t)}) contre {v.get('target')}"
                                                          for t, v in tests.items() if isinstance(v, dict)) + ".")
    success = k.get("success")
    if success:
        lines.append(f"- Réussite : {SUCCESS_RULE.get(success, success)}.")
    degs = degrees(module)
    if len(degs) > 2:  # un système à deux issues n'a que réussite / échec (`success`)
        line = f"- Degrés de réussite, du pire au meilleur (champ `degree` de ta sortie) : {', '.join(f'{d} ({label(module, d)})' for d in degs)}."
        margin = k.get("critical_margin")
        if margin:
            line += (f" Marge critique {margin} : total ≥ cible + {margin} → {degs[-1]} ; total ≤ cible − {margin} → "
                     f"{degs[0]}.")
        lines.append(line)
    naturals = k.get("natural_results") or {}
    if naturals:
        lines.append("- Résultats naturels du dé : " + " ; ".join(
            f"{t} : " + ", ".join(f"{n} → {r} ({label(module, r)})" for n, r in v.items())
            for t, v in naturals.items() if isinstance(v, dict)) + ". Aucun autre résultat naturel n'a d'effet.")
    multiplier = ((data.get("damage") or {}).get("critical") or {}).get("dice_multiplier")
    if (data.get("critical") or {}).get("damage") == "double_dice" and multiplier:
        lines.append(f"- Critique : les dés de dégâts sont multipliés par {multiplier}, pas les bonus fixes.")
    elif data.get("critical") or data.get("damage"):
        lines.append("- Critiques : " + json.dumps({key: data[key] for key in ("critical", "damage") if key in data},
                                                   ensure_ascii=False) + ".")
    scale = [s for s in data.get("dc_scale") or [] if isinstance(s, dict)]
    if scale:
        lines.append(f"- Échelle des difficultés ({MODULE_REF}) : "
                     + ", ".join(f"{label(module, s.get('key', ''))} {s.get('dc')}" for s in scale) + ".")
    group = data.get("group_check")
    if group:
        lines.append("- Jet de groupe : " + json.dumps(group, ensure_ascii=False) + ".")
    ability = k.get("ability_modifier") or {}
    if "base" in ability and "divisor" in ability:
        lines.append(f"- Modificateur de caractéristique absent de la fiche : (valeur − {ability['base']}) // {ability['divisor']}.")
    elif ability:
        lines.append("- Modificateurs de caractéristique : lus tels quels sur la fiche, aucune formule.")
    if k.get("bonus_types"):
        lines.append(f"- Types de bonus : {_pairs(dict.fromkeys(k['bonus_types']), module)}.")
    economy = (_facet(module, "action_economy").get("data") or {})
    per_turn = [p for p in economy.get("per_turn") or [] if isinstance(p, dict)]
    if per_turn:
        lines.append("- Économie d'action par tour : " + ", ".join(
            f"{p.get('label') or p.get('id')} ×{p.get('count')} ({TIMING.get(str(p.get('timing')), p.get('timing'))})"
            for p in per_turn) + ".")
    move = economy.get("movement") or {}
    if move:
        lines.append(f"- Déplacement : {move.get('label') or 'selon la vitesse'}"
                     + (" (coûte une action)" if move.get("costs_action") else "") + ".")
    refs = sorted({r for p in [*per_turn, move] for r in p.get("rules") or [] if isinstance(r, str)})
    if refs:
        lines.append("- Règles à lire pour ces actions (get_section, ou get_entity pour <type>/<slug>) : " + ", ".join(refs) + ".")
    return "\n".join(lines)
