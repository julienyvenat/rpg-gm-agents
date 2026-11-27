"""Brouillon d'architecte de référence (mode factice) et sa variante défaillante."""
from __future__ import annotations

import copy


def L(en, fr=None):
    return {"en": en, "fr": fr or en}


def pregen(key, name, summary, class_, species, background, prompt) -> dict:
    return {"key": key, "name": L(name), "summary": L(summary), "class_ref": class_, "species_ref": species,
            "background_ref": background, "portrait_prompt": prompt}


def gold() -> dict:
    scene = lambda key, **kw: {"key": key, "title": L(f"Scène {key}"), "objective": L("Avancer"), "location_key": None, "npc_keys": [],  # noqa: E731
                               "outcomes": [], "encounters": [], "clues": [], "gm_secret": None, **kw}
    return {"lore": {"key": "apercu", "title": L("La côte grise"), "summary": L("Brume et contrebande."), "body": L("Jadis...")},
            "locations": [{"key": "crique", "name": L("La crique"), "description": L("Une crique cachée."), "terrain": None, "gm_secret": None},
                          {"key": "phare", "name": L("Le phare"), "description": L("Un phare éteint."), "terrain": None, "gm_secret": L("Une cache sous la lanterne.")}],
            "factions": [{"key": "contrebandiers", "name": L("Les contrebandiers"), "purpose": L("Le profit"), "description": None, "gm_secret": None}],
            "npcs": [{"key": "mara", "name": L("Mara"), "role": L("Capitaine du port"), "appearance": None, "description": L("Sévère mais juste."),
                      "gm_secret": L("Elle dirige les contrebandiers."), "base_monster": None, "faction_key": "contrebandiers", "home_location_key": "crique"},
                     {"key": "brute", "name": L("La brute"), "role": L("Homme de main"), "appearance": None, "description": L("Un colosse."),
                      "gm_secret": None, "base_monster": "bandit", "faction_key": "contrebandiers", "home_location_key": None}],
            "scenario": {"key": "brume", "title": L("Brume sur la côte"), "summary": L("Retrouver le navire disparu."), "premise": L("Un navire a disparu."),
                         "objectives": [L("Retrouver le navire")], "starting_conditions": [L("La nuit tombe")], "conclusions": [L("Les contrebandiers sont arrêtés")],
                         "acts": [{"key": "acte1", "title": L("Arrivée"), "objective": L("Atteindre le port"), "scenes": [
                             scene("s1", location_key="crique", npc_keys=["mara"], outcomes=[{"key": "parler", "text": L("Elle parle"), "next_scene_key": "s2"}],
                                   clues=[{"key": "registre", "text": L("Un registre falsifié"), "discovery": L("Fouiller le bureau"), "target_keys": ["mara", "phare"]}]),
                             scene("s2", location_key="phare", npc_keys=["brute"], outcomes=[{"key": "fuir", "text": L("Fuite"), "next_scene_key": "s1"}],
                                   encounters=[{"key": "embuscade", "context": L("Une embuscade"), "base_monster": "bandit", "count": 2}])]}],
                         "pregens": [pregen("garde", "Brann", "Ancien garde du phare, il connaît chaque rocher de la côte.", "fighter", "dwarf", "soldier",
                                            "A stout dwarf guard with a grey beard and a lantern, weathered armor"),
                                     pregen("erudite", "Ilyane", "Archiviste du port, elle a vu le registre falsifié.", "wizard", "elf", "sage",
                                            "An elven scholar in a salt-stained blue robe holding a ledger"),
                                     pregen("pickpocket", "Tobi", "Ancien mousse des contrebandiers, il veut se racheter.", "rogue", "halfling", "criminal",
                                            "A young halfling rogue in a patched sailor coat, hood up, sly smile")]}}


def no_clues() -> dict:
    d = copy.deepcopy(gold())
    for a in d["scenario"]["acts"]:
        for s in a["scenes"]:
            s["clues"] = []
    return d
