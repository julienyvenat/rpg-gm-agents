"""Essai du kit sur une scène de région et une carte découpée dedans (CDC « Décors et cartes de combat en 3D », lot 4).

Lancé sous Blender (module bpy) par `tests/test_kit_carte3d.py` : `python tests/kit_carte3d_region.py <dossier>`.
Construit par script une vallée de 300 × 200 m (relief au nord, rivière, route, forêts, bourg, tour visible de loin),
l'exporte en carte de région (`--region`), découpe dans sa scène enregistrée la clairière de la rivière (20 × 16 cases
de 5 pieds), la détaille (mur de rochers, rocher déplaçable) et l'exporte en carte de combat. Mesure ensuite que la
clairière non détaillée, rendue par le kit, ressemble à son emprise sur l'image de la région, et pas à la zone voisine ;
écrit `analyse.json` dans le dossier.
"""
from __future__ import annotations

import json
import math
import os
import sys

import bpy
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "rpg_gm_agents"))
import kit_carte3d as kit  # noqa: E402

W, H = 300.0, 200.0  # étendue de la région en mètres : 30 × 20 cases de 10 m
ORIGIN = (150.0, 40.0)  # coin sud-ouest de la clairière dans la région
CUT = ("20x16", 5, "ft")  # 30 × 24 m
COLORS = {"herbe": (0.22, 0.42, 0.12), "eau": (0.08, 0.25, 0.6), "route": (0.5, 0.38, 0.22), "arbre": (0.05, 0.2, 0.06),
          "toit": (0.6, 0.15, 0.1), "pierre": (0.5, 0.5, 0.48), "roche": (0.35, 0.33, 0.3)}


def material(name: str):
    mat = bpy.data.materials.get(name) or bpy.data.materials.new(name)
    mat.diffuse_color = (*COLORS[name], 1)
    if mat.node_tree is None:
        mat.use_nodes = True
    mat.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = (*COLORS[name], 1)
    return mat


def height(x: float, y: float) -> float:
    """Relief : montagnes au nord, plaine plate au sud où coule la rivière."""
    return max(0.0, (y - 110) / 90) ** 2 * 40 * (0.7 + 0.3 * math.sin(x / 23))


def terrain() -> None:
    nx, ny = 60, 40
    verts = [(i * W / nx, j * H / ny, height(i * W / nx, j * H / ny)) for j in range(ny + 1) for i in range(nx + 1)]
    faces = [(j * (nx + 1) + i, j * (nx + 1) + i + 1, (j + 1) * (nx + 1) + i + 1, (j + 1) * (nx + 1) + i)
             for j in range(ny) for i in range(nx)]
    mesh = bpy.data.meshes.new("relief")
    mesh.from_pydata(verts, [], faces)
    ob = bpy.data.objects.new("relief", mesh)
    bpy.context.scene.collection.objects.link(ob)
    ob.data.materials.append(material("herbe"))


def block(name: str, x0: float, y0: float, x1: float, y1: float, z0: float, z1: float, mat: str, **props):
    bpy.ops.mesh.primitive_cube_add(size=2)
    ob = bpy.context.active_object
    ob.name = name
    ob.scale = ((x1 - x0) / 2, (y1 - y0) / 2, (z1 - z0) / 2)
    ob.location = ((x0 + x1) / 2, (y0 + y1) / 2, (z0 + z1) / 2)
    bpy.ops.object.transform_apply(scale=True)
    ob.data.materials.append(material(mat))
    for k, v in props.items():
        ob[k] = v
    return ob


def tree(name: str, x: float, y: float, r: float = 2.0) -> None:
    bpy.ops.mesh.primitive_cone_add(radius1=r, depth=3 * r, location=(x, y, height(x, y) + 1.5 * r))
    bpy.context.active_object.name = name
    bpy.context.active_object.data.materials.append(material("arbre"))


def build_region() -> None:
    bpy.ops.wm.read_factory_settings(use_empty=True)
    terrain()
    block("riviere", 161, 0, 169, 110, 0.0, 0.1, "eau")  # la rivière descend des montagnes vers le sud
    block("route", 0, 96, 300, 102, 0.0, 0.12, "route")  # la route traverse la vallée et guide le regard
    for k in range(14):  # forêt de l'ouest
        tree(f"foret-{k}", 30 + (k % 5) * 9, 40 + (k // 5) * 10)
    for k, (x, y) in enumerate([(153, 44), (155, 58), (176, 46), (178, 60), (172, 53)]):
        tree(f"bosquet-{k}", x, y)  # bosquet autour de la clairière, de part et d'autre de la rivière
    for k in range(6):  # le bourg à l'est de la route
        block(f"maison-{k}", 230 + (k % 3) * 14, 106 + (k // 3) * 12, 240 + (k % 3) * 14, 114 + (k // 3) * 12, 0.0,
              6.0, "toit")
    bpy.ops.mesh.primitive_cylinder_add(radius=4, depth=35, location=(255, 150, height(255, 150) + 17.5))
    bpy.context.active_object.name = "tour"  # repère visible de loin
    bpy.context.active_object.data.materials.append(material("pierre"))


def load(path: str) -> np.ndarray:
    im = bpy.data.images.load(path)
    w, h = im.size
    a = np.array(im.pixels[:], dtype=np.float32).reshape(h, w, 4)[::-1, :, :3]  # lignes de haut en bas
    bpy.data.images.remove(im)
    return a


def blocks(img: np.ndarray, n: tuple[int, int]) -> np.ndarray:
    """Couleur moyenne de n[0] × n[1] blocs."""
    h, w = img.shape[:2]
    return np.array([[img[j * h // n[1]:(j + 1) * h // n[1], i * w // n[0]:(i + 1) * w // n[0]].mean(axis=(0, 1))
                      for i in range(n[0])] for j in range(n[1])])


def crop(img: np.ndarray, bbox) -> np.ndarray:
    h, w = img.shape[:2]
    x0, y0, x1, y1 = bbox
    return img[round(y0 * h):round(y1 * h), round(x0 * w):round(x1 * w)]


def render_reference(path: str, grid: kit.Grid) -> None:
    stage = kit.Stage(bpy, grid, 8)
    try:
        stage.ambiance("jour")
        stage.show(None, set())
        stage.render(path, "WEBP", False)
    finally:
        stage.close()


def main() -> None:
    out = sys.argv[1]
    os.makedirs(out, exist_ok=True)
    region_dir, cut_blend, cut_dir = (os.path.join(out, n) for n in ("vallee", "clairiere.blend", "clairiere"))
    build_region()
    kit.main(["kit", "--", "--id", "map/vallee", "--nom-fr", "Vallée", "--nom-en", "Valley", "--region",
              "--grille", "30x20", "--distance", "10", "--unite", "m", "--px", "20", "--echantillons", "8",
              "--sortie", region_dir, "--droits", "--zip"])
    # La découpe part de la scène conservée dans le paquet de la région, comme pour un créateur qui la reprend.
    grille, distance, unite = CUT
    code = kit.main(["kit", "--", "--blend", os.path.join(region_dir, "scene.blend"), "--decoupe", "--origine",
                     f"{ORIGIN[0]},{ORIGIN[1]}", "--grille", grille, "--distance", str(distance), "--unite", unite,
                     "--sortie", cut_blend])
    assert code == 0
    bpy.ops.wm.open_mainfile(filepath=cut_blend)
    names = sorted(ob.name for ob in bpy.context.scene.objects)
    grid = kit.parse_grid(grille, distance, unite, 25)
    reference = os.path.join(out, "clairiere-brute-jour.webp")
    render_reference(reference, grid)  # la clairière telle que découpée, avant tout détail
    # Détail ajouté par l'IA au découpage : un éboulis qui ferme le passage au nord-ouest et un rocher déplaçable.
    c = grid.cell_m
    block("wall:eboulis", 2 * c, 13 * c - 0.3, 8 * c, 13 * c + 0.3, 0.0, 2.5, "roche")
    block("prop:rocher@place", 12 * c, 3 * c, 13 * c, 4 * c, 0.0, 1.2, "roche", state="place")
    block("prop:rocher@pousse", 13 * c, 3 * c, 14 * c, 4 * c, 0.0, 1.2, "roche")
    bpy.ops.wm.save_mainfile()
    kit.main(["kit", "--", "--id", "map/clairiere", "--nom-fr", "Clairière de la rivière", "--nom-en", "River glade",
              "--grille", grille, "--distance", str(distance), "--unite", unite, "--px", "25", "--echantillons", "8",
              "--ambiances", "jour,nuit", "--sortie", cut_dir, "--droits", "--zip"])
    doc = json.load(open(os.path.join(cut_dir, "carte.json"), encoding="utf-8"))
    region_img, cut_img = load(os.path.join(region_dir, "ambiances/jour.webp")), load(reference)
    bbox = doc["region"]["bbox"]
    width = bbox[2] - bbox[0]
    n = (5, 4)
    here = blocks(crop(region_img, bbox), n)
    beside = blocks(crop(region_img, [bbox[0] + width, bbox[1], bbox[2] + width, bbox[3]]), n)
    seen = blocks(cut_img, n)
    with open(os.path.join(out, "analyse.json"), "w", encoding="utf-8") as f:
        json.dump({"cut_objects": names, "region_px": list(region_img.shape[:2]), "cut_px": list(cut_img.shape[:2]),
                   "ecart_emprise": float(np.abs(seen - here).mean()),
                   "ecart_voisine": float(np.abs(seen - beside).mean()),
                   "bleu_centre": float(seen[:, 2, 2].mean() - seen[:, 0, 2].mean())}, f)


if __name__ == "__main__":
    main()
