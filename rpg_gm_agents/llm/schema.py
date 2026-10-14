"""Aides JSON Schema : schéma strict pour OpenAI, schéma simplifié pour Gemini."""
from __future__ import annotations

import copy
from typing import Any

_GEMINI_DROP = {"title", "additionalProperties", "default", "$defs", "definitions", "examples", "const"}


def inline_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """Résout les $ref locaux (pydantic produit des $defs) ; refuse les références récursives."""
    defs = {**schema.get("$defs", {}), **schema.get("definitions", {})}

    def walk(node: Any, stack: tuple[str, ...]) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str):
                name = ref.rsplit("/", 1)[-1]
                if name in stack or name not in defs:
                    raise ValueError("Unsupported recursive or unknown $ref")
                merged = {**walk(defs[name], stack + (name,)), **{k: v for k, v in node.items() if k != "$ref"}}
                return merged
            return {k: walk(v, stack) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v, stack) for v in node]
        return node

    return walk(copy.deepcopy(schema), ())


def strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Schéma accepté par `response_format: json_schema, strict: true` (tous champs requis)."""
    out = inline_refs(schema)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("type") == "object" or "properties" in node:
                props = node.setdefault("properties", {})
                node["required"] = list(props)
                node["additionalProperties"] = False
            for k in ("$defs", "definitions", "default"):
                node.pop(k, None)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(out)
    return out


def gemini_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Sous-ensemble OpenAPI accepté par Gemini (`anyOf` Optional → nullable)."""
    out = inline_refs(schema)

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            node = {k: v for k, v in node.items() if k not in _GEMINI_DROP}
            any_of = node.get("anyOf")
            if isinstance(any_of, list):
                non_null = [a for a in any_of if a.get("type") != "null"]
                if len(non_null) == 1 and len(any_of) == 2:
                    node.pop("anyOf")
                    node.update(walk(non_null[0]))
                    node["nullable"] = True
            return {k: (walk(v) if k != "properties" else {pk: walk(pv) for pk, pv in v.items()})
                    for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return walk(out)
