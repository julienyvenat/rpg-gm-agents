"""Aides JSON Schema : schéma strict pour OpenAI/OpenRouter, sous-ensemble OpenAPI pour Gemini."""
from __future__ import annotations

import copy
from typing import Any

_GEMINI_DROP = {"title", "additionalProperties", "default", "$defs", "definitions", "examples"}
_META = ("$defs", "definitions", "default", "title")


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
                return {**walk(defs[name], stack + (name,)), **{k: walk(v, stack) for k, v in node.items() if k != "$ref"}}
            return {k: (walk(v, stack) if k != "properties" else {pk: walk(pv, stack) for pk, pv in v.items()})
                    for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v, stack) for v in node]
        return node

    out = walk(copy.deepcopy(schema), ())
    for k in ("$defs", "definitions"):
        out.pop(k, None)
    return out


def _const_to_enum(node: dict[str, Any]) -> None:
    if "const" in node:
        node["enum"] = [node.pop("const")]


def strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Schéma accepté par `response_format: json_schema, strict: true` (tous champs requis, objets fermés).

    Les objets à clés libres (`dict[str, X]`) ne sont pas exprimables en mode strict : ValueError.
    Les noms de propriétés (même `default`, `title`, `$defs`…) ne sont jamais traités comme des mots-clés.
    """
    out = inline_refs(schema)

    def walk(node: Any) -> Any:
        if isinstance(node, list):
            return [walk(v) for v in node]
        if not isinstance(node, dict):
            return node
        node = {k: v for k, v in node.items() if k not in _META}
        _const_to_enum(node)
        if "properties" in node or node.get("type") == "object":
            props = node.get("properties")
            if not props:
                raise ValueError("Free-form objects (dict) are not supported in strict structured output")
            node["properties"] = {k: walk(v) for k, v in props.items()}
            node["required"] = list(props)
            node["additionalProperties"] = False
        return {k: (v if k == "properties" else walk(v)) for k, v in node.items()}

    return walk(out)


def gemini_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Sous-ensemble OpenAPI accepté par Gemini (`anyOf` Optional → nullable, `const` → enum)."""
    out = inline_refs(schema)

    def walk(node: Any) -> Any:
        if isinstance(node, list):
            return [walk(v) for v in node]
        if not isinstance(node, dict):
            return node
        node = {k: v for k, v in node.items() if k not in _GEMINI_DROP}
        _const_to_enum(node)
        any_of = node.get("anyOf")
        if isinstance(any_of, list) and len(any_of) == 2 and any(a.get("type") == "null" for a in any_of):
            non_null = next(a for a in any_of if a.get("type") != "null")
            node.pop("anyOf")
            node.update(walk(non_null))
            node["nullable"] = True
        return {k: ({pk: walk(pv) for pk, pv in v.items()} if k == "properties" else walk(v))
                for k, v in node.items()}

    return walk(out)
