"""Essai du kit d'export sur une salle simple (CDC « Décors et cartes de combat en 3D », lot 0).

Lancé sous Blender (module bpy) par `tests/test_kit_carte3d.py` : `python tests/kit_carte3d_salle.py <sortie>`.
Construit par script, sans dessiner de mur, une salle de 6 × 4 cases sur une carte de 8 × 6 : murs, fenêtre, porte,
porte secrète (rendue comme un mur), torche, estrade, coffre (deux états), piège (réservé au MJ) et un pilier de décor.
Exporte avec le kit, puis mesure les images rendues et écrit `analyse.json` à côté du paquet.
"""
from __future__ import annotations

import json
import os
import sys

import bpy
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "rpg_gm_agents"))
import kit_carte3d as kit  # noqa: E402

CELL = 1.5  # 5 ft
COLORS = {"sol": (0.55, 0.55, 0.52), "mur": (0.18, 0.17, 0.16), "bois": (0.45, 0.22, 0.08), "or": (0.95, 0.7, 0.05),
          "piege": (0.95, 0.02, 0.02), "verre": (0.4, 0.7, 0.9), "estrade": (0.4, 0.38, 0.33)}


def material(name: str):
    mat = bpy.data.materials.get(name) or bpy.data.materials.new(name)
    mat.diffuse_color = (*COLORS[name], 1)
    if mat.node_tree is None:
        mat.use_nodes = True
    mat.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = (*COLORS[name], 1)
    return mat


def box(name: str, x0: float, y0: float, x1: float, y1: float, z1: float, mat: str, z0: float = 0.0, **props):
    """Boîte entre deux coins en cases (x, y) et deux hauteurs en mètres."""
    bpy.ops.mesh.primitive_cube_add(size=2)
    ob = bpy.context.active_object
    ob.name = name
    ob.scale = (abs(x1 - x0) * CELL / 2, abs(y1 - y0) * CELL / 2, (z1 - z0) / 2)
    ob.location = ((x0 + x1) * CELL / 2, (y0 + y1) * CELL / 2, (z0 + z1) / 2)
    bpy.ops.object.transform_apply(scale=True)
    ob.data.materials.append(material(mat))
    for k, v in props.items():
        ob[k] = v
    return ob


def wall(name: str, x0: float, y0: float, x1: float, y1: float, mat: str = "mur", **props):
    t = 0.1  # demi-épaisseur en cases
    if y0 == y1:
        return box(name, x0, y0 - t, x1, y1 + t, 3.0, mat, **props)
    return box(name, x0 - t, y0, x1 + t, y1, 3.0, mat, **props)


def build_room() -> None:
    bpy.ops.wm.read_factory_settings(use_empty=True)
    box("sol", 0, 0, 8, 6, 0.0, "sol", z0=-0.2)
    wall("wall:nord-o", 1, 5, 4, 5)
    wall("window:fenetre", 4, 5, 5, 5, "verre")
    wall("wall:nord-e", 5, 5, 7, 5)
    wall("wall:ouest", 1, 1, 1, 5)
    wall("wall:sud-o", 1, 1, 3, 1)
    wall("door:porte@closed", 3, 1, 4, 1, "bois")
    box("door:porte@open", 2.9, 1, 3.1, 2, 3.0, "bois")
    wall("wall:sud-e", 4, 1, 7, 1)
    wall("wall:est-s", 7, 1, 7, 3)
    secret_wall = wall("door:secrete@wall", 7, 3, 7, 4)
    secret_closed = wall("door:secrete@closed", 7, 3, 7, 4, "bois", secret=True, dc=15)
    # États de la porte secrète rangés ensemble : l'aspect de mur reste sur l'image de base (DC-18).
    secret_wall.parent, secret_wall.matrix_parent_inverse = secret_closed, secret_closed.matrix_world.inverted()
    box("door:secrete@open", 6, 2.9, 7, 3.1, 3.0, "bois")
    wall("wall:est-n", 7, 4, 7, 5)
    box("elev:estrade", 1.1, 3.6, 2.5, 4.9, 0.6, "estrade")
    box("prop:coffre@closed", 5.2, 1.6, 5.8, 2.1, 0.6, "or", state="closed")
    box("prop:coffre@open", 5.2, 1.6, 5.8, 2.4, 0.3, "or")
    box("gm:piege", 4.1, 3.1, 4.9, 3.9, 0.05, "piege")
    # Trésor réservé au MJ, rangé sous le coffre ouvert : il ne doit pas sortir dans le calque du coffre (DC-19).
    tresor, coffre = box("gm:tresor", 5.35, 1.8, 5.65, 2.1, 0.45, "piege", z0=0.35), bpy.data.objects["prop:coffre@open"]
    tresor.parent, tresor.matrix_parent_inverse = coffre, coffre.matrix_world.inverted()  # reste en place
    bpy.ops.mesh.primitive_cylinder_add(radius=0.35, depth=3, location=(3 * CELL, 3 * CELL, 1.5))
    bpy.context.active_object.name = "pilier"
    bpy.context.active_object.data.materials.append(material("mur"))
    bpy.ops.object.light_add(type="POINT", location=(2 * CELL, 2 * CELL, 2.0))
    torch = bpy.context.active_object
    torch.name = "light:torche"
    torch.data.color = (1.0, 0.8, 0.4)
    torch["bright"], torch["dim"] = 4, 8


def region(img: np.ndarray, bbox, grid: kit.Grid, shrink: float = 0.25) -> np.ndarray:
    """Pixels d'une zone (fractions, origine en haut à gauche), resserrée pour éviter les bords."""
    h, w = img.shape[:2]
    x0, y0, x1, y1 = bbox
    dx, dy = (x1 - x0) * shrink, (y1 - y0) * shrink
    return img[int((y0 + dy) * h):max(int((y0 + dy) * h) + 1, int((y1 - dy) * h)),
               int((x0 + dx) * w):max(int((x0 + dx) * w) + 1, int((x1 - dx) * w)), :3]


def load(path: str) -> np.ndarray:
    im = bpy.data.images.load(path)
    w, h = im.size
    a = np.array(im.pixels[:], dtype=np.float32).reshape(h, w, 4)[::-1]  # lignes de haut en bas
    bpy.data.images.remove(im)
    return a


def analyse(out: str) -> dict:
    doc = json.load(open(os.path.join(out, "carte.json"), encoding="utf-8"))
    g = doc["grid"]
    grid = kit.Grid(g["cells"][0], g["cells"][1], g["distance_per_cell"], g["unit"], g["cell_px"])
    layers = {(lay["element"], lay["state"]): lay for lay in doc["layers"]}
    result: dict = {}
    for amb in [a["name"] for a in doc["ambiances"]]:
        base = load(os.path.join(out, f"ambiances/{amb}.webp"))
        mean = {k: region(base, layers[k]["bbox"], grid).mean(axis=(0, 1)).tolist() for k in layers}
        # Le mur voisin de la porte secrète, au même endroit décalé d'une case vers le nord.
        sx0, sy0, sx1, sy1 = layers[("door:secrete", "closed")]["bbox"]
        step = 1 / grid.cells_y
        result[amb] = {"mean": {f"{k[0]}@{k[1]}": v for k, v in mean.items()},
                       "secret_as_wall": region(base, [sx0, sy0, sx1, sy1], grid).mean(axis=(0, 1)).tolist(),
                       "wall_next": region(base, [sx0, sy0 - step, sx1, sy1 - step], grid).mean(axis=(0, 1)).tolist(),
                       "floor": region(base, [0.525, 0.6, 0.6, 0.733333], grid).mean(axis=(0, 1)).tolist(),
                       "shape": list(base.shape[:2])}
    ctrl = load(os.path.join(out, "controle.png"))
    piege = layers[("gm:piege", None)]["bbox"]
    result["controle_piege"] = region(ctrl, piege, grid).mean(axis=(0, 1)).tolist()
    return result


def main() -> None:
    out = sys.argv[1]
    build_room()
    # Le .blend du créateur est enregistré sous un chemin connu : aucun PNG du paquet ne doit le laisser lire.
    blend = os.path.join(out + "-createur", "clairiere.blend")
    os.makedirs(os.path.dirname(blend), exist_ok=True)
    bpy.ops.wm.save_as_mainfile(filepath=blend)
    kit.main(["kit", "--", "--id", "map/salle-essai", "--nom-fr", "Salle d'essai", "--nom-en", "Test room",
              "--grille", "8x6", "--distance", "5", "--unite", "ft", "--px", "40", "--echantillons", "8",
              "--sortie", out, "--droits", "--zip"])
    result = analyse(out)
    # Image de référence : la même scène dont on a supprimé portes, éléments mobiles et éléments MJ (la porte secrète
    # garde son aspect de mur), rendue avec la même caméra et le même éclairage que le kit.
    for ob in list(bpy.context.scene.objects):
        if ob.name.startswith(("door:", "prop:", "gm:")) and not ob.name.endswith("@wall"):
            bpy.data.objects.remove(ob, do_unlink=True)
    grid = kit.parse_grid("8x6", 5, "ft", 40)
    stage = kit.Stage(bpy, grid, 8)
    reference = out + "-reference-jour.webp"
    try:
        stage.ambiance("jour")
        stage.show(None, set())
        stage.render(reference, "WEBP", False)
    finally:
        stage.close()
    base, ref = load(os.path.join(out, "ambiances/jour.webp")), load(reference)
    result["base_vs_reference"] = float(np.abs(base[..., :3] - ref[..., :3]).max())
    coffre = load(os.path.join(out, "calques/jour/prop.coffre.open.png"))
    redness = coffre[..., 0] - np.maximum(coffre[..., 1], coffre[..., 2])  # l'or du coffre : 0,25 ; le rouge : 0,6
    result["rouge_calque_coffre"] = int(((coffre[..., 3] > 0.5) & (redness > 0.4)).sum())
    with open(os.path.join(out, "analyse.json"), "w", encoding="utf-8") as f:
        json.dump(result, f)


if __name__ == "__main__":
    main()
