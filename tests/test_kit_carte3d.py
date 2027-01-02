"""Kit d'export des cartes 3D (CDC « Décors et cartes de combat en 3D », lot 0, DC-5 à DC-10, DC-13, DC-14, DC-18, DC-19).

Partie sans Blender : noms, géométrie, conversions, contrôles, manifeste, région et découpe (lot 4, DC-11). Essais sous
Blender sur une salle simple (`tests/kit_carte3d_salle.py`) et sur une région et sa clairière découpée
(`tests/kit_carte3d_region.py`) : joués seulement si RPG_BLENDER_PYTHON désigne un Python avec le module bpy.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import struct
import sys
import zipfile
import zlib
from pathlib import Path

import pytest

from rpg_gm_agents import kit_carte3d as kit

CELL = 1.5
GRID = kit.Grid(8, 6, 5, "ft", 40)


def box(name: str, x0: float, y0: float, x1: float, y1: float, z: float = 3.0, **props) -> dict:
    """Objet relevé comme par `collect` : boîte entre deux coins en cases, coins dans l'ordre de `bound_box`."""
    xa, xb, ya, yb = x0 * CELL, x1 * CELL, y0 * CELL, y1 * CELL
    corners = [(xa, ya, 0), (xa, ya, z), (xa, yb, z), (xa, yb, 0), (xb, ya, 0), (xb, ya, z), (xb, yb, z), (xb, yb, 0)]
    return {"name": name, "corners": corners, "verts": [(c[0], c[1]) for c in corners], "props": props, "color": None,
            "location": ((xa + xb) / 2, (ya + yb) / 2, z / 2), "top_area": (xb - xa) * (yb - ya)}


def wall(name: str, x0: float, y0: float, x1: float, y1: float, **props) -> dict:
    t = 0.1
    return box(name, x0, y0 - t, x1, y1 + t, **props) if y0 == y1 else box(name, x0 - t, y0, x1 + t, y1, **props)


def room(**skip: bool) -> list[dict]:
    """La salle de l'essai : 6 × 4 cases, porte au sud, porte secrète à l'est, fenêtre au nord."""
    obs = [
        box("sol", 0, 0, 8, 6, 0.0),
        wall("wall:nord-o", 1, 5, 4, 5), wall("window:fenetre", 4, 5, 5, 5), wall("wall:nord-e", 5, 5, 7, 5),
        wall("wall:ouest", 1, 1, 1, 5), wall("wall:sud-o", 1, 1, 3, 1), wall("door:porte@closed", 3, 1, 4, 1),
        box("door:porte@open", 2.9, 1, 3.1, 2), wall("wall:sud-e", 4, 1, 7, 1), wall("wall:est-s", 7, 1, 7, 3),
        wall("door:secrete@wall", 7, 3, 7, 4), wall("door:secrete@closed", 7, 3, 7, 4, secret=True, dc=15),
        box("door:secrete@open", 6, 2.9, 7, 3.1), wall("wall:est-n", 7, 4, 7, 5),
        box("elev:estrade", 1.1, 3.6, 2.5, 4.9, 0.6),
        box("prop:coffre@closed", 5.2, 1.6, 5.8, 2.1, 0.6, state="closed"), box("prop:coffre@open", 5.2, 1.6, 5.8, 2.4),
        box("gm:piege", 4.1, 3.1, 4.9, 3.9, 0.05), box("gm:tresor", 5.35, 1.8, 5.65, 2.1, 0.45),
        {"name": "light:torche", "corners": [(3, 3, 2)] * 8, "verts": [], "props": {"bright": 4, "dim": 8},
         "color": (1.0, 0.8, 0.4), "location": (2 * CELL, 2 * CELL, 2.0)},
    ]
    return [ob for ob in obs if not skip.get(ob["name"].split(":", 1)[-1].replace("-", "_").replace("@", "_"))]


ELEMENT_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
FILE = re.compile(r"^(ambiances/[a-z]+\.webp|calques/[a-z]+/[a-z]+\.[a-z0-9-]+(\.[a-z0-9-]+)?\.png|scene\.blend|controle\.png)$")


def area(c: list[float]) -> float:
    pts = list(zip(c[::2], c[1::2]))
    return abs(sum(x0 * y1 - x1 * y0 for (x0, y0), (x1, y1) in zip(pts, pts[1:] + pts[:1]))) / 2


def codex_problems(doc: dict) -> list[str]:
    """Ce que rpg-codex (modèle des murs, `domain/maps.py`) et le contrat du paquet refuseraient dans `carte.json`."""
    bad: list[str] = []

    def frac(v) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1

    for key in ("walls", "lights", "elevation_zones", "difficult_terrain"):
        ids = [e.get("id") for e in doc[key]]
        bad += [f"{key}: id {i!r}" for i in ids if not isinstance(i, str) or not ELEMENT_ID.match(i)]
        bad += [f"{key}: ids en double" for _ in [1] if len(set(ids)) != len(ids)]
    for w in doc["walls"]:
        c = w["c"]
        if len(c) != 4 or not all(map(frac, c)) or (c[0], c[1]) == (c[2], c[3]):
            bad.append(f"mur {w['id']} : c {c}")
        if w["kind"] not in ("wall", "window", "door") or w["kind"] == "door" and w.get("door") not in (
                "open", "closed", "locked"):
            bad.append(f"mur {w['id']} : type")
        if "height" in w and not 0 < w["height"] <= 1000:
            bad.append(f"mur {w['id']} : hauteur {w['height']}")
        if "dc" in w and (not isinstance(w["dc"], int) or not 1 <= w["dc"] <= 40):
            bad.append(f"mur {w['id']} : dc")
    for lt in doc["lights"]:
        if not (frac(lt["x"]) and frac(lt["y"]) and 0 <= lt["bright"] <= lt["dim"] <= 1000 and lt["dim"] > 0
                and isinstance(lt["on"], bool) and (lt["color"] is None or re.fullmatch(r"#[0-9a-f]{6}", lt["color"]))):
            bad.append(f"lumière {lt}")
    for key in ("elevation_zones", "difficult_terrain"):
        for z in doc[key]:
            if not 6 <= len(z["c"]) <= 200 or len(z["c"]) % 2 or not all(map(frac, z["c"])) or area(z["c"]) < 1e-6:
                bad.append(f"{key} {z['id']} : c")
            if key == "elevation_zones" and not 0 < z["height"] <= 1000:
                bad.append(f"zone {z['id']} : hauteur")
    if "layers" in doc and doc["layers"] and "files" in doc["layers"][0]:
        paths = [f["file"] for lay in doc["layers"] for f in lay["files"].values()]
        paths += [a["file"] for a in doc["ambiances"]] + [doc["scene"]["file"], doc["control_render"]["file"]]
        bad += [f"fichier {p}" for p in paths if not FILE.match(p) or ".." in p]
        bad += ["fichiers en double" for _ in [1] if len(set(paths)) != len(paths)]
    return bad


def trapped() -> list[dict]:
    """Une scène qui tente de casser le kit : noms, valeurs et formes que rpg-codex refuserait."""
    def light(name, **props):
        return {"name": name, "corners": [(3, 3, 2)] * 8, "verts": [], "props": props, "color": None,
                "location": (3.0, 3.0, 2.0)}
    l_shape = box("elev:mezzanine", 1, 1, 3, 3, 1.0)
    l_shape["verts"] = [(1.5, 1.5), (4.5, 1.5), (4.5, 3.0), (3.0, 3.0), (3.0, 4.5), (1.5, 4.5)]
    l_shape["top_area"] = 2.25 * 3  # aire réelle du L (trois carrés de 1,5 m), moins que son enveloppe
    return room() + [
        box("prop:a-b@c", 5, 4, 5.5, 4.5), box("prop:a@b-c", 5.5, 4, 6, 4.5),
        box("prop:x@a/../../../../evil", 2, 2, 2.5, 2.5),
        light("light:maj", color="#FFCC66"), light("light:rouge", color="rouge"), light("light:eteinte", on="false"),
        light("light:mots", bright="x"),
        wall("door:dure@closed", 1, 2, 1, 3, dc="facile"), box("door:dure@open", 1, 2, 1.2, 3),
        wall("wall:dehors", 9, 7, 10, 7), box("wall:plat", 1, 1, 2, 1.2, 0.0004),
        l_shape,
    ]


def codes(data: dict) -> list[tuple[str, str | None]]:
    return [(c["code"], c["element"]) for c in data["controls"]]


def test_names():
    assert kit.parse_name("sol") is None
    assert kit.parse_name("wall:nord") == ("wall", "nord", None)
    assert kit.parse_name("door:d1@open") == ("door", "d1", "open")
    assert kit.parse_name("prop:coffre") == ("prop", "coffre", None)
    assert kit.parse_name("light:t@x") == ("light", "t@x", None)  # seuls door et prop ont des états


def test_centerline_follows_the_long_axis_of_a_rotated_box():
    # Boîte de 3 × 0,2 tournée de 90° : coins du monde après rotation (x, y) → (-y, x).
    local = [(-1.5, -0.1, 0), (-1.5, -0.1, 1), (-1.5, 0.1, 1), (-1.5, 0.1, 0),
             (1.5, -0.1, 0), (1.5, -0.1, 1), (1.5, 0.1, 1), (1.5, 0.1, 0)]
    a, b = kit.centerline([(-y + 5, x + 5, z) for x, y, z in local])
    assert [tuple(round(v, 6) for v in p) for p in (a, b)] == [(5, 3.5), (5, 6.5)]


def test_hull_drops_inner_points():
    assert sorted(kit.hull([(0, 0), (2, 0), (2, 2), (0, 2), (1, 1)])) == [(0, 0), (0, 2), (2, 0), (2, 2)]


def test_grid_scale_comes_from_the_rules_module():
    assert kit.parse_grid("8x6", 5, "ft", 100).cell_m == pytest.approx(1.5)
    assert kit.parse_grid("8x6", 2, "m", 100).cell_m == 2
    assert kit.parse_grid("8x6", 2, "m", 100).feet(4) == pytest.approx(26.67, abs=0.01)
    big = kit.parse_grid("200x200", 5, "ft", 100)  # 20 000 px : ramené sous les limites de rpg-codex
    assert big.cells_x * big.px <= kit.MAX_SIDE and (big.cells_x * big.px) ** 2 <= kit.MAX_PIXELS
    for bad in ("8", "0x6", "201x5", "axb"):
        with pytest.raises(ValueError):
            kit.parse_grid(bad, 5, "ft", 100)
    with pytest.raises(ValueError):
        kit.parse_grid("8x6", 0, "ft", 100)


def test_room_gives_the_walls_doors_and_lights_of_the_scene():
    data = kit.build(room(), GRID)
    assert data["controls"] == []
    walls = {w["id"]: w for w in data["walls"]}
    assert set(walls) == {"nord-o", "fenetre", "nord-e", "ouest", "sud-o", "porte", "sud-e", "est-s", "secrete", "est-n"}
    assert walls["fenetre"]["kind"] == "window"
    assert walls["porte"] == {"id": "porte", "kind": "door", "c": [0.375, 0.833333, 0.5, 0.833333], "door": "closed",
                              "height": 3.0}
    assert walls["secrete"] | {"c": None} == {"id": "secrete", "kind": "door", "c": None, "door": "closed",
                                              "height": 3.0, "secret": True, "discovered": False, "dc": 15}
    assert walls["ouest"]["c"] == [0.125, 0.833333, 0.125, 0.166667]
    assert data["lights"] == [{"id": "torche", "x": 0.25, "y": 0.666667, "bright": 20, "dim": 40, "color": "#ffcc66",
                               "on": True}]
    assert data["elevation_zones"][0]["id"] == "estrade" and data["elevation_zones"][0]["height"] == 0.6
    assert len(data["elevation_zones"][0]["c"]) == 8


def test_base_image_hides_doors_props_and_gm_elements_but_keeps_the_secret_door_as_a_wall():
    data = kit.build(room(), GRID)
    hidden = set(data["base_hidden"])
    assert {"door:porte@closed", "door:porte@open", "door:secrete@closed", "door:secrete@open",
            "prop:coffre@closed", "prop:coffre@open", "gm:piege", "gm:tresor"} == hidden
    layers = {(lay["element"], lay["state"]): lay for lay in data["layers"]}
    assert set(layers) == {("door:porte", "closed"), ("door:porte", "open"), ("door:secrete", "closed"),
                           ("door:secrete", "open"), ("prop:coffre", "closed"), ("prop:coffre", "open"),
                           ("gm:piege", None), ("gm:tresor", None)}
    assert layers[("gm:piege", None)]["visibility"] == "gm"
    assert layers[("gm:tresor", None)]["visibility"] == "gm"
    assert all(lay["visibility"] == "all" for k, lay in layers.items() if not k[0].startswith("gm:"))
    assert layers[("door:secrete", "closed")]["secret"] and not layers[("door:porte", "closed")]["secret"]
    assert [k for k, lay in layers.items() if lay["initial"]] == [("gm:piege", None), ("gm:tresor", None),
                                                                 ("door:porte", "closed"),
                                                                 ("door:secrete", "closed"), ("prop:coffre", "closed")]
    assert layers[("prop:coffre", "closed")]["bbox"] == [0.65, 0.65, 0.725, 0.733333]


def test_open_wall_is_reported_without_blocking():
    data = kit.build(room(est_n=True), GRID)
    assert ("mur_ouvert", "door:secrete") in codes(data)
    assert any(w["id"] == "secrete" for w in data["walls"])  # l'export continue


def test_door_off_the_grid_is_reported():
    obs = [ob for ob in room() if not ob["name"].startswith("door:porte")]
    obs.append(wall("door:porte@closed", 3.5, 1, 4, 1))
    obs.append(box("door:porte@open", 3.4, 1, 3.6, 2))
    assert ("porte_non_alignee", "door:porte") in codes(kit.build(obs, GRID))


def test_secret_door_without_its_wall_look_and_missing_states_are_reported():
    data = kit.build(room(secrete_wall=True, porte_open=True), GRID)
    assert ("porte_secrete_sans_mur", "door:secrete") in codes(data)
    assert ("etat_manquant", "door:porte") in codes(data)
    door = kit.build([wall("door:d1@ouverte", 1, 1, 2, 1)], GRID)
    assert ("etat_inconnu", "door:d1") in codes(door)


def test_bad_names_ids_and_duplicates_are_reported():
    data = kit.build([wall("mur:x", 1, 1, 2, 1), wall("wall:Nord", 1, 1, 2, 1), wall("wall:a.001", 1, 1, 2, 1),
                      wall("wall:a", 1, 1, 2, 1), wall("window:a", 2, 1, 3, 1), box("gm:a", 1, 1, 2, 2),
                      box("prop:a", 1, 1, 2, 2)], GRID)
    assert codes(data) == [("nom_inconnu", "mur:x"), ("id_invalide", "wall:Nord"), ("id_invalide", "wall:a.001"),
                           ("id_double", "window:a")] + [("mur_ouvert", "wall:a")] * 2
    assert [lay["element"] for lay in data["layers"]] == ["gm:a", "prop:a"]  # ids des calques par type


def test_no_wall_out_of_map_and_bad_light_are_reported():
    light = {"name": "light:l", "corners": [(0, 0, 0)] * 8, "verts": [], "props": {"bright": 9, "dim": 2},
             "color": None, "location": (1, 1, 1)}
    data = kit.build([box("elev:e", 7, 5, 9, 7, 1.0), light], GRID)
    assert codes(data) == [("hors_carte", "elev:e"), ("lumiere_invalide", "light:l"), ("aucun_mur", None)]
    assert all(0 <= v <= 1 for v in data["elevation_zones"][0]["c"])  # ramenée dans la carte


def test_manifest_lists_every_file_with_its_sha256():
    data = kit.build(room(), GRID)
    amb = ["jour", "nuit"]
    paths = ["scene.blend", "controle.png"] + [f"ambiances/{a}.webp" for a in amb] + [
        kit.layer_file(a, lay) for a in amb for lay in data["layers"]]
    doc = kit.manifest(map_id="map/salle", names={"fr": "Salle", "en": "Room"}, grid=GRID, ambiances=amb, data=data,
                       files={p: "0" * 64 for p in paths}, rights=False, blender="5.3.1")
    assert doc["format"] == "rpg-carte-3d" and doc["version"] == 1 and doc["kit"]["version"] == kit.KIT_VERSION
    assert doc["grid"] == {"cells": [8, 6], "cell_px": 40, "distance_per_cell": 5, "unit": "ft", "cell_m": 1.5}
    assert doc["image"] == {"width": 320, "height": 240}
    assert [a["file"] for a in doc["ambiances"]] == ["ambiances/jour.webp", "ambiances/nuit.webp"]
    assert doc["scene"]["visibility"] == "gm" and doc["control_render"]["visibility"] == "gm"
    piege = next(lay for lay in doc["layers"] if lay["element"] == "gm:piege")
    assert piege["files"]["nuit"]["file"] == "calques/nuit/gm.piege.png" and "object" not in piege
    assert codex_problems(doc) == []
    assert doc["controls"] == [{"code": "droits_non_declares", "element": None}]
    assert json.loads(json.dumps(doc)) == doc


def test_room_data_is_accepted_by_the_codex_model():
    assert codex_problems(kit.build(room(), GRID)) == []


def test_trapped_scene_is_reported_and_never_yields_data_the_codex_refuses():
    data = kit.build(trapped(), GRID)
    assert codex_problems(data) == []
    found = codes(data)
    for expected in [("etat_invalide", "prop:x"), ("lumiere_invalide", "light:rouge"),
                     ("lumiere_invalide", "light:eteinte"), ("lumiere_invalide", "light:mots"),
                     ("valeur_invalide", "door:dure"), ("hors_carte", "wall:dehors"),
                     ("zone_non_convexe", "elev:mezzanine")]:
        assert expected in found, (expected, found)
    lights = {lt["id"]: lt for lt in data["lights"]}
    assert lights["maj"]["color"] == "#ffcc66" and set(lights) == {"torche", "maj"}
    walls = {w["id"]: w for w in data["walls"]}
    assert "dehors" not in walls and "dc" not in walls["dure"] and "height" not in walls["plat"]
    assert "mezzanine" not in {z["id"] for z in data["elevation_zones"]}
    assert "prop:x@a/../../../../evil" in data["base_hidden"]  # jamais sur l'image de base, même mal nommé
    files = {kit.layer_file("jour", lay) for lay in data["layers"]}
    assert len(files) == len(data["layers"]) and all(".." not in f for f in files)
    assert kit.layer_file("jour", {"kind": "prop", "id": "a-b", "state": "c"}) != \
        kit.layer_file("jour", {"kind": "prop", "id": "a", "state": "b-c"})


def test_positions_in_controls_are_cells_from_the_top_left_like_the_image():
    data = kit.build(room(est_n=True), GRID)
    assert {"code": "mur_ouvert", "element": "door:secrete", "detail": {"at": [7, 2]}} in data["controls"]


def test_layers_out_of_map_duplicate_states_tiny_zones_and_unknown_prefixes():
    obs = room() + [box("gm:dehors", 9, 7, 10, 8), box("prop:boite", 6, 4, 6.5, 4.5), box("prop:boite@default", 6, 4, 6.5, 4.5),
                    box("door:porte@closed", 3, 0.9, 4, 1.1), box("difficult:fine", 3, 3, 3.004, 3.004, 0.1),
                    box("mj:tresor", 2, 2, 2.5, 2.5), box("difficult:creuse", 2, 2, 3, 3, 0.1)]
    obs[-1]["top_area"] = None  # objet sans faces : le contour ne se vérifie pas
    data = kit.build(obs, GRID)
    found = codes(data)
    for expected in [("hors_carte", "gm:dehors"), ("id_double", "door:porte@closed"), ("zone_invalide", "difficult:fine"),
                     ("nom_inconnu", "mj:tresor"), ("zone_invalide", "difficult:creuse")]:
        assert expected in found, (expected, found)
    assert ("id_double", "prop:boite@default") in found  # prop:boite est déjà l'état « default »
    assert "gm:dehors" not in {lay["element"] for lay in data["layers"]}
    assert all(lay["bbox"][0] < lay["bbox"][2] and lay["bbox"][1] < lay["bbox"][3] for lay in data["layers"])
    assert "mj:tresor" in data["base_hidden"]  # préfixe mal tapé : caché par prudence
    assert codex_problems(data) == []


def test_render_visibility_stops_at_the_nearest_named_object():
    data = kit.build(room(), GRID)
    hidden = set(data["base_hidden"])

    def base(*chain):  # objet, puis ses parents
        return kit.visible(list(chain), None, hidden)

    # DC-18 : l'aspect de mur d'une porte secrète, rangé sous son état fermé (caché), reste sur l'image de base.
    assert base("door:secrete@wall", "door:secrete@closed")
    assert not base("door:secrete@closed") and not base("poignee", "door:porte@closed")
    # DC-19 : un élément MJ reste caché, même rangé sous du décor ; sous un coffre, hors du calque du coffre.
    assert not base("gm:piege", "dalles") and base("dalles")
    assert not kit.visible(["gm:tresor", "prop:coffre@open"], {"prop:coffre@open"}, hidden)
    assert kit.visible(["couvercle", "prop:coffre@open"], {"prop:coffre@open"}, hidden)
    assert kit.visible(["gm:tresor", "prop:coffre@open"], {"gm:tresor"}, hidden)
    assert not kit.visible(["dalles"], {"gm:tresor"}, hidden)
    # Le décor rangé sous une lumière de jeu (support de torche) reste sur la base.
    assert base("support", "light:torche")


def test_secrets_survive_odd_nesting_and_refused_doors():
    goblin = [box("prop:gobelin@debout", 5, 4, 5.5, 4.5), box("prop:gobelin@mort", 5, 4, 5.5, 4.5)]
    for ob in goblin:
        ob["parents"] = ["gm:embuscade"]  # ennemi à états rangé sous un élément MJ
    dup = wall("wall:secrete", 1, 2, 1, 3)  # même id que la porte secrète : la porte est refusée (id_double)
    obs = room()
    obs.insert(1, dup)
    data = kit.build(obs + goblin + [box("gm:embuscade", 5, 4, 5.5, 4.5)], GRID)
    assert {lay["visibility"] for lay in data["layers"] if lay["element"] == "prop:gobelin"} == {"gm"}
    assert ("id_double", "door:secrete") in codes(data)
    # L'aspect de mur reste sur l'image de base : un mur le double dans les données, sinon la vue passerait à travers.
    kept = [w for w in data["walls"] if w["kind"] == "wall" and w["c"] == [0.875, 0.5, 0.875, 0.333333]]
    assert len(kept) == 1 and kept[0]["id"] != "secrete"
    assert codex_problems(data) == []


def test_stand_in_walls_never_take_a_door_id_and_one_gm_state_makes_the_whole_prop_gm():
    obs = [wall("wall:aa", 1, 2, 1, 3), wall("door:aa@wall", 7, 3, 7, 4),
           wall("door:mur-secret-1@closed", 3, 1, 4, 1), box("door:mur-secret-1@open", 2.9, 1, 3.1, 2)]
    data = kit.build(obs, GRID)
    assert ("id_double", "door:mur-secret-1") not in codes(data)
    assert [w["id"] for w in data["walls"] if w["kind"] == "door"] == ["mur-secret-1"]
    assert any(w["id"].startswith("mur-secret-") and w["kind"] == "wall" for w in data["walls"])
    half = [box("prop:m@a", 5, 4, 5.5, 4.5), box("prop:m@b", 5, 4, 5.5, 4.5)]
    half[0]["parents"] = ["gm:g"]
    assert {lay["visibility"] for lay in kit.build(half, GRID)["layers"]} == {"gm"}


def test_secret_flag_written_as_text_stays_secret():
    obs = [ob for ob in room() if not ob["name"].startswith("door:secrete")]
    obs += [wall("door:s@closed", 7, 3, 7, 4, secret="true"), box("door:s@open", 6, 2.9, 7, 3.1)]
    data = kit.build(obs, GRID)
    s = next(w for w in data["walls"] if w["id"] == "s")
    assert s.get("secret") is True
    assert ("valeur_invalide", "door:s") in codes(data) and ("porte_secrete_sans_mur", "door:s") in codes(data)


def test_door_flags_must_be_booleans():
    obs = [ob for ob in room() if not ob["name"].startswith("door:porte")]
    obs += [wall("door:porte@closed", 3, 1, 4, 1, locked="false", secret="non"), box("door:porte@open", 2.9, 1, 3.1, 2)]
    data = kit.build(obs, GRID)
    porte = next(w for w in data["walls"] if w["id"] == "porte")
    assert porte["door"] == "closed" and porte["secret"] is True  # drapeau illisible : secret par prudence
    assert ("valeur_invalide", "door:porte") in codes(data)
    ok = kit.build([wall("door:d@closed", 1, 1, 2, 1, locked=1), wall("door:d@open", 1, 1, 2, 1)], GRID)
    assert ok["walls"][0]["door"] == "locked"


def test_printed_report_lists_the_same_controls_as_the_manifest():
    data = kit.build(room(), GRID)
    assert kit.all_controls(data, rights=False) == [{"code": "droits_non_declares", "element": None}]
    assert "droits_non_declares" in kit.report(kit.all_controls(data, rights=False))
    assert kit.report(kit.all_controls(data, rights=True)) == "Contrôles : rien à signaler."


def test_arguments():
    args = kit.parse_args(["blender", "-b", "--python", "x.py", "--", "--id", "map/crypte", "--grille", "12x10",
                           "--distance", "5", "--unite", "ft", "--sortie", "out"])
    assert args.ambiances == ["jour", "crepuscule", "nuit"] and args.grid.cells_x == 12 and not args.droits
    for bad in (["--id", "crypte"], ["--ambiances", "jour,midi"], ["--ambiances", "jour,jour"], ["--unite", "km"]):
        base = {"--id": "map/crypte", "--grille": "12x10", "--distance": "5", "--unite": "ft", "--sortie": "o"}
        base[bad[0]] = bad[1]
        with pytest.raises(SystemExit):
            kit.parse_args(["x", *[v for kv in base.items() for v in kv]])


def test_region_scene_needs_no_wall_and_says_its_level():
    grid = kit.Grid(20, 15, 100, "m", 40)  # région de 2 km × 1,5 km, cases de 100 m
    assert kit.build([box("relief", 0, 0, 20, 15, 0.0)], grid, region=True)["controls"] == []
    assert codes(kit.build([box("relief", 0, 0, 20, 15, 0.0)], grid)) == [("aucun_mur", None)]
    data = kit.build([], grid, region=True)
    doc = kit.manifest(map_id="map/vallee", names={"fr": "Vallée", "en": "Valley"}, grid=grid, ambiances=["jour"],
                       data=data, files={p: "0" * 64 for p in ("scene.blend", "controle.png", "ambiances/jour.webp")},
                       rights=True, blender="5.3.1", level="region")
    assert doc["map"]["level"] == "region" and "region" not in doc and doc["controls"] == []
    assert doc["grid"]["cell_m"] == 100 and doc["image"] == {"width": 800, "height": 600}
    assert codex_problems(doc) == []


def test_cut_bbox_is_the_place_of_the_grid_in_the_region_image():
    grid = kit.Grid(10, 8, 5, "ft", 50)  # 15 m × 12 m
    # Région de 300 m × 200 m ; coin sud-ouest de la zone à (150, 40) : x de 150 à 165, y de 40 à 52 (nord en haut).
    assert kit.cut_bbox((150, 40), grid, (300, 200)) == [0.5, round(148 / 200, 6), 0.55, 0.8]
    assert kit.cut_bbox((0, 0), grid, (15, 12)) == [0.0, 0.0, 1.0, 1.0]  # la région entière
    for origin in ((-1, 0), (290, 0), (0, 190)):
        assert kit.cut_bbox(origin, grid, (300, 200)) is None  # la zone sort de la région
    # La taille de l'emprise en mètres est celle de la grille de la carte découpée (critère de cohérence du codex).
    x0, y0, x1, y1 = kit.cut_bbox((150, 40), grid, (300, 200))
    assert (x1 - x0) * 300 == pytest.approx(grid.width_m) and (y1 - y0) * 200 == pytest.approx(grid.height_m)


def test_region_link_uses_the_exported_grid_and_reports_a_cut_out_of_the_region():
    cut = {"region": "map/vallee", "origin_m": [150, 40], "region_m": [300, 200]}
    data = kit.build(room(), GRID)
    assert kit.region_link(cut, GRID, data) == {"map_id": "map/vallee",
                                                "bbox": kit.cut_bbox((150, 40), GRID, (300, 200))}
    assert kit.region_link(None, GRID, data) is None and data["controls"] == []
    big = kit.Grid(200, 200, 5, "ft", 8)  # 300 m × 300 m : plus haute que la région
    assert kit.region_link(cut, big, data) is None
    assert codes(data) == [("decoupe_hors_region", None)]
    doc = kit.manifest(map_id="map/clairiere", names={"fr": "Clairière", "en": "Glade"}, grid=GRID,
                       ambiances=["jour"], data=kit.build(room(), GRID), rights=True, blender="5.3.1",
                       files={p: "0" * 64 for p in ["scene.blend", "controle.png", "ambiances/jour.webp"] + [
                           kit.layer_file("jour", lay) for lay in kit.build(room(), GRID)["layers"]]},
                       region=kit.region_link(cut, GRID, kit.build(room(), GRID)))
    assert doc["region"]["map_id"] == "map/vallee" and "level" not in doc["map"] and codex_problems(doc) == []


def test_outside_is_seen_from_above():
    corners = box("arbre", 10, 10, 11, 11)["corners"]  # 15 à 16,5 m
    assert kit.outside(corners, 0, 0, 14, 14) and kit.outside(corners, 17, 0, 30, 30)
    assert not kit.outside(corners, 0, 0, 15.5, 15.5) and not kit.outside(corners, 16, 16, 30, 30)


def test_region_and_cut_arguments():
    base = ["x", "--grille", "10x8", "--distance", "5", "--unite", "ft"]
    args = kit.parse_args([*base, "--id", "map/vallee", "--region", "--sortie", "o"])
    assert args.region and args.ambiances == ["jour"]
    args = kit.parse_args([*base, "--decoupe", "--origine", "150, 40.5", "--sortie", "clairiere.blend"])
    assert args.decoupe and args.origine == (150.0, 40.5) and args.id is None
    for bad in (["--decoupe", "--sortie", "c.blend"], ["--decoupe", "--origine", "1;2", "--sortie", "c.blend"],
                ["--decoupe", "--origine", "1,2", "--sortie", "dossier"],
                ["--decoupe", "--origine", "1,2", "--sortie", "c.blend", "--region"],
                ["--id", "map/a", "--origine", "1,2", "--sortie", "o"], ["--sortie", "o"]):
        with pytest.raises(SystemExit):
            kit.parse_args([*base, *bad])


def test_kit_has_no_platform_secret_or_network_access():
    text = Path(kit.__file__).read_text(encoding="utf-8")
    for word in ("import requests", "import httpx", "urllib", "socket", "os.environ", "getenv", "token", "api_key"):
        assert word not in text


BLENDER = os.environ.get("RPG_BLENDER_PYTHON")


def png_chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    out, i = [], 8
    while i < len(data):
        n = struct.unpack(">I", data[i:i + 4])[0]
        out.append((data[i + 4:i + 8], data[i + 8:i + 8 + n]))
        i += 12 + n
    return out


def png_bytes(*extra: tuple[bytes, bytes]) -> bytes:
    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    head = struct.pack(">IIBBBBB", 2, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\x0a\x14\x1e\x28\x32\x3c")
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + b"".join(chunk(k, b) for k, b in extra)
            + chunk(b"IDAT", idat) + chunk(b"IEND", b""))


def test_png_text_blocks_are_dropped_and_pixels_stay_the_same(tmp_path):
    path = tmp_path / "a.png"
    path.write_bytes(png_bytes((b"tEXt", b"File\x00/home/moi/clairiere.blend"), (b"iTXt", b"x\x00\x00\x00\x00\x00/home/moi"),
                               (b"zTXt", b"k\x00\x00" + zlib.compress(b"/home/moi")), (b"pHYs", b"\x00" * 9)))
    before = png_chunks(path.read_bytes())
    kit.strip_png_text(str(path))
    after = png_chunks(path.read_bytes())
    assert [k for k, _ in after] == [b"IHDR", b"pHYs", b"IDAT", b"IEND"]
    assert [c for c in after if c[0] in (b"IHDR", b"IDAT")] == [c for c in before if c[0] in (b"IHDR", b"IDAT")]
    assert b"/home/moi" not in path.read_bytes()
    kit.strip_png_text(str(path))  # sans bloc texte : le fichier reste tel quel
    assert png_chunks(path.read_bytes()) == after


@pytest.mark.skipif(not BLENDER, reason="essai sous Blender : RPG_BLENDER_PYTHON (Python avec le module bpy)")
def test_simple_room_exported_by_blender(tmp_path):
    out = tmp_path / "salle"
    # Un PNG du créateur déjà dans le dossier de sortie n'appartient pas au kit : il doit rester tel quel.
    croquis = out / "refs" / "croquis.png"
    croquis.parent.mkdir(parents=True)
    croquis.write_bytes(png_bytes((b"tEXt", b"Comment\x00note du createur")))
    subprocess.run([BLENDER, str(Path(__file__).with_name("kit_carte3d_salle.py")), str(out)], check=True,
                   timeout=900, stdout=subprocess.DEVNULL)
    doc = json.loads((out / "carte.json").read_text(encoding="utf-8"))
    expected = kit.build(room(), GRID)
    assert doc["controls"] == [] and codex_problems(doc) == []
    assert doc["walls"] == expected["walls"] and doc["lights"] == expected["lights"]
    assert doc["elevation_zones"] == expected["elevation_zones"]
    files = [doc["scene"], doc["control_render"], *doc["ambiances"]] + [
        f for lay in doc["layers"] for f in lay["files"].values()]
    assert len(files) == 2 + 3 + 3 * 8
    for f in files:
        assert hashlib.sha256((out / f["file"]).read_bytes()).hexdigest() == f["sha256"]
    with zipfile.ZipFile(f"{out}.zip") as z:
        assert sorted(z.namelist()) == sorted(["carte.json", *(f["file"] for f in files)])
    # Aucun bloc texte des PNG (calques, rendu de contrôle) ne porte le chemin du .blend du créateur.
    assert croquis.read_bytes() == png_bytes((b"tEXt", b"Comment\x00note du createur"))
    pngs = sorted(p for p in out.rglob("*.png") if p != croquis)
    assert len(pngs) == 1 + 3 * 8
    for png in pngs:
        assert not any(c in (b"tEXt", b"iTXt", b"zTXt") for c, _ in png_chunks(png.read_bytes())), png
        assert b"clairiere" not in png.read_bytes() and str(tmp_path).encode() not in png.read_bytes(), png
    seen = json.loads((out / "analyse.json").read_text(encoding="utf-8"))
    # DC-18, DC-19 : l'image de base est celle de la scène sans portes, éléments mobiles ni éléments MJ.
    assert seen["base_vs_reference"] < 0.02, seen["base_vs_reference"]  # écart maximal d'un pixel : 0,0 en pratique
    # DC-19 : le trésor MJ rangé sous le coffre ouvert n'est pas dans le calque du coffre, visible de tous.
    assert seen["rouge_calque_coffre"] == 0, seen["rouge_calque_coffre"]
    for amb in ("jour", "crepuscule", "nuit"):
        m = seen[amb]
        assert m["shape"] == [240, 320]
        # Porte secrète rendue comme le mur voisin (DC-18).
        assert max(abs(a - b) for a, b in zip(m["secret_as_wall"], m["wall_next"])) < 0.05
        # Ni piège rouge (DC-19) ni coffre doré (DC-5) sur l'image de base : pas plus rouge ni plus doré que le sol
        # d'une case vide (à l'ombre ou non, le rouge pur du piège et l'or du coffre dépasseraient de loin).
        def red(c):
            return c[0] - max(c[1], c[2])

        def gold(c):
            return min(c[0], c[1]) - c[2]

        assert red(m["mean"]["gm:piege@None"]) < red(m["floor"]) + 0.1, (amb, m)
        assert gold(m["mean"]["prop:coffre@closed"]) < gold(m["floor"]) + 0.1, (amb, m)
    assert red(seen["controle_piege"]) > 0.4  # le rendu de contrôle montre tout, piège compris


@pytest.mark.skipif(not BLENDER, reason="essai sous Blender : RPG_BLENDER_PYTHON (Python avec le module bpy)")
def test_region_scene_and_a_glade_cut_in_it_by_blender(tmp_path):
    """Lot 4 (DC-11) : la scène de région donne la carte de région ; la clairière découpée dedans est à sa place."""
    subprocess.run([BLENDER, str(Path(__file__).with_name("kit_carte3d_region.py")), str(tmp_path)], check=True,
                   timeout=900, stdout=subprocess.DEVNULL)
    region = json.loads((tmp_path / "vallee" / "carte.json").read_text(encoding="utf-8"))
    assert region["map"]["level"] == "region" and "region" not in region and region["controls"] == []
    assert [a["name"] for a in region["ambiances"]] == ["jour"] and codex_problems(region) == []
    glade = json.loads((tmp_path / "clairiere" / "carte.json").read_text(encoding="utf-8"))
    assert "level" not in glade["map"] and codex_problems(glade) == []
    # Emprise de la clairière sur l'image de la région : 30 × 24 m à (150, 40) dans une vallée de 300 × 200 m.
    assert glade["region"] == {"map_id": "map/vallee", "bbox": [0.5, 0.68, 0.6, 0.8]}
    x0, y0, x1, y1 = glade["region"]["bbox"]
    assert (x1 - x0) * 300 == pytest.approx(glade["grid"]["cells"][0] * glade["grid"]["cell_m"])
    assert (y1 - y0) * 200 == pytest.approx(glade["grid"]["cells"][1] * glade["grid"]["cell_m"])
    assert [w["id"] for w in glade["walls"]] == ["eboulis"]  # détail ajouté après la découpe
    seen = json.loads((tmp_path / "analyse.json").read_text(encoding="utf-8"))
    # Seuls les objets de la zone restent dans la scène découpée (ni forêt de l'ouest, ni bourg, ni tour, ni route).
    assert seen["cut_objects"] == ["bosquet-0", "bosquet-1", "bosquet-2", "bosquet-3", "bosquet-4", "relief", "riviere"]
    # La clairière rendue par le kit ressemble à son emprise sur l'image de la région, pas à la zone voisine.
    assert seen["ecart_emprise"] < 0.02 < 0.05 < seen["ecart_voisine"], seen
    assert seen["bleu_centre"] > 0.2  # la rivière passe au milieu de la clairière, comme sur la région
