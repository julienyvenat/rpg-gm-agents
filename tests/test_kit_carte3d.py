"""Kit d'export des cartes 3D (CDC « Décors et cartes de combat en 3D », lot 0, DC-5 à DC-10, DC-13, DC-14, DC-18, DC-19).

Partie sans Blender : noms, géométrie, conversions, contrôles, manifeste. Essai sous Blender sur une salle simple
(`tests/kit_carte3d_salle.py`) : joué seulement si RPG_BLENDER_PYTHON désigne un Python avec le module bpy.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import zipfile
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
            "location": ((xa + xb) / 2, (ya + yb) / 2, z / 2)}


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
        box("gm:piege", 4.1, 3.1, 4.9, 3.9, 0.05),
        {"name": "light:torche", "corners": [(3, 3, 2)] * 8, "verts": [], "props": {"bright": 4, "dim": 8},
         "color": (1.0, 0.8, 0.4), "location": (2 * CELL, 2 * CELL, 2.0)},
    ]
    return [ob for ob in obs if not skip.get(ob["name"].split(":", 1)[-1].replace("-", "_").replace("@", "_"))]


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
            "prop:coffre@closed", "prop:coffre@open", "gm:piege", "light:torche"} == hidden
    layers = {(lay["element"], lay["state"]): lay for lay in data["layers"]}
    assert set(layers) == {("door:porte", "closed"), ("door:porte", "open"), ("door:secrete", "closed"),
                           ("door:secrete", "open"), ("prop:coffre", "closed"), ("prop:coffre", "open"),
                           ("gm:piege", None)}
    assert layers[("gm:piege", None)]["visibility"] == "gm"
    assert all(lay["visibility"] == "all" for k, lay in layers.items() if k[0] != "gm:piege")
    assert layers[("door:secrete", "closed")]["secret"] and not layers[("door:porte", "closed")]["secret"]
    assert [k for k, lay in layers.items() if lay["initial"]] == [("gm:piege", None), ("door:porte", "closed"),
                                                                 ("door:secrete", "closed"), ("prop:coffre", "closed")]
    assert layers[("prop:coffre", "closed")]["bbox"] == [0.65, 0.65, 0.725, 0.733333]


def test_open_wall_is_reported_without_blocking():
    data = kit.build(room(est_n=True), GRID)
    assert ("mur_ouvert", "door:secrete") in codes(data)
    assert {"code": "mur_ouvert", "element": "door:secrete", "detail": {"at": [7, 4]}} in data["controls"]  # en cases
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
    assert piege["files"]["nuit"]["file"] == "calques/nuit/gm-piege.png" and "object" not in piege
    assert doc["controls"] == [{"code": "droits_non_declares", "element": None}]
    assert json.loads(json.dumps(doc)) == doc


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


def test_kit_has_no_platform_secret_or_network_access():
    text = Path(kit.__file__).read_text(encoding="utf-8")
    for word in ("import requests", "import httpx", "urllib", "socket", "os.environ", "getenv", "token", "api_key"):
        assert word not in text


BLENDER = os.environ.get("RPG_BLENDER_PYTHON")


@pytest.mark.skipif(not BLENDER, reason="essai sous Blender : RPG_BLENDER_PYTHON (Python avec le module bpy)")
def test_simple_room_exported_by_blender(tmp_path):
    out = tmp_path / "salle"
    subprocess.run([BLENDER, str(Path(__file__).with_name("kit_carte3d_salle.py")), str(out)], check=True,
                   timeout=900, stdout=subprocess.DEVNULL)
    doc = json.loads((out / "carte.json").read_text(encoding="utf-8"))
    expected = kit.build(room(), GRID)
    assert doc["controls"] == []
    assert doc["walls"] == expected["walls"] and doc["lights"] == expected["lights"]
    assert doc["elevation_zones"] == expected["elevation_zones"]
    files = [doc["scene"], doc["control_render"], *doc["ambiances"]] + [
        f for lay in doc["layers"] for f in lay["files"].values()]
    assert len(files) == 2 + 3 + 3 * 7
    for f in files:
        assert hashlib.sha256((out / f["file"]).read_bytes()).hexdigest() == f["sha256"]
    with zipfile.ZipFile(f"{out}.zip") as z:
        assert sorted(z.namelist()) == sorted(["carte.json", *(f["file"] for f in files)])
    seen = json.loads((out / "analyse.json").read_text(encoding="utf-8"))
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
