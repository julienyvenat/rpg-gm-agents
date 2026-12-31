"""Toutes les sorties structurées du service passent `strict_schema` (YVE-533).

OpenAI et OpenRouter (`response_format` strict) refusent un objet à clés libres (`dict[str, X]`) : `strict_schema` lève
avant l'envoi, et un passage de préparation en continu s'arrêtait sur cette erreur. Les modèles sont retrouvés dans le
code (chaque appel `llm.structured(rôle, messages, Modèle, …)`) : un nouvel appel est couvert sans modifier ce test.
"""
import ast
import importlib
import pathlib

import pytest
from pydantic import BaseModel

import rpg_gm_agents
from rpg_gm_agents.llm.schema import strict_schema

ROOT = pathlib.Path(rpg_gm_agents.__file__).parent
# Appels dont le modèle est choisi à l'exécution : la variable et les modèles qu'elle peut prendre.
DYNAMIC = {("agents/art_direction.py", "schema"): ("ArtDirectionDesign", "BoardDesign")}


def structured_models() -> dict[str, type[BaseModel]]:
    found: dict[str, type[BaseModel]] = {}
    dynamic = set()
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        calls = [node for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "structured"
                 and len(node.args) >= 3 and isinstance(node.args[2], ast.Name)]
        if not calls:
            continue
        module = importlib.import_module("rpg_gm_agents." + rel[:-3].replace("/", "."))
        for call in calls:
            name = call.args[2].id
            value = getattr(module, name, None)
            names = (name,) if isinstance(value, type) else DYNAMIC.get((rel, name))
            assert names, f"{rel}:{call.lineno} : modèle de sortie structurée inconnu ({name}), à ajouter à DYNAMIC"
            if not isinstance(value, type):
                dynamic.add((rel, name))
            for model_name in names:
                model = getattr(module, model_name)
                assert issubclass(model, BaseModel)
                found[f"{rel}:{model_name}"] = model
    assert dynamic == set(DYNAMIC)  # une entrée de DYNAMIC qui ne sert plus est retirée
    return found


MODELS = structured_models()


def test_the_scan_finds_the_structured_outputs():
    assert len(MODELS) >= 30 and "agents/preparer.py:ScenePreparation" in MODELS


@pytest.mark.parametrize("name", sorted(MODELS))
def test_every_structured_output_is_accepted_in_strict_mode(name):
    strict_schema(MODELS[name].model_json_schema())
