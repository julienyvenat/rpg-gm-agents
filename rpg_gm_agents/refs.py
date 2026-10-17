"""Référence d'univers : forme inter-services `codex:universe/<slug>` stockée et renvoyée partout ; l'identifiant local du
codex `universe/<slug>` n'existe qu'au moment d'appeler le codex (`codex_universe_id`), en un point unique.

La forme courte `universe/<slug>` reste acceptée temporairement à l'entrée (compatibilité) et est normalisée.
"""
from __future__ import annotations

import re
from typing import Any

SLUG = r"[a-z0-9]+(?:[_-][a-z0-9]+)*"
UNIVERSE_REF_MAX = 128
_INTER = re.compile(rf"codex:universe/{SLUG}")
_LOCAL = re.compile(rf"universe/{SLUG}")
CODEX_PREFIX = "codex:"


def normalize_universe_ref(value: Any) -> str:
    """`codex:universe/<slug>` ou `universe/<slug>` -> `codex:universe/<slug>` ; sinon ValueError explicite."""
    if not isinstance(value, str):
        raise ValueError("universe_ref must be a string")
    if len(value) > UNIVERSE_REF_MAX:
        raise ValueError(f"universe_ref is longer than {UNIVERSE_REF_MAX} characters")
    if _INTER.fullmatch(value):
        return value
    if _LOCAL.fullmatch(value):
        return CODEX_PREFIX + value
    service, sep, local = value.partition(":")
    if sep and service != "codex":
        raise ValueError("universe_ref must reference the codex service (codex:universe/<slug>)")
    if not (local if sep else value).startswith("universe/"):
        raise ValueError("universe_ref must reference a universe (codex:universe/<slug>)")
    raise ValueError("universe_ref has an invalid slug (codex:universe/<slug>)")


def codex_universe_id(ref: str | None) -> str | None:
    """Seul point de conversion vers l'identifiant local du codex (`universe/<slug>`), au moment de l'appel."""
    if ref is None:
        return None
    return normalize_universe_ref(ref).removeprefix(CODEX_PREFIX)


def same_universe(a: Any, b: Any) -> bool:
    """Comparaison entre services sur la forme normalisée (une référence invalide n'est égale à rien)."""
    try:
        return normalize_universe_ref(a) == normalize_universe_ref(b)
    except ValueError:
        return False


def foreign_universe_ids(data: Any, expected_local: str, *, _depth: int = 0) -> bool:
    """Vrai si une réponse du codex porte un `universe_id` différent de l'identifiant local demandé.

    `universe_id: null` (contenu rattaché à aucun univers) n'est pas un univers étranger."""
    if _depth > 12:
        return False
    if isinstance(data, dict):
        if data.get("universe_id") is not None and data["universe_id"] != expected_local:
            return True
        return any(foreign_universe_ids(v, expected_local, _depth=_depth + 1) for v in data.values())
    if isinstance(data, list):
        return any(foreign_universe_ids(v, expected_local, _depth=_depth + 1) for v in data)
    return False
