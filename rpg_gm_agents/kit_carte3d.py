"""Kit d'export des cartes 3D de JDR 4.0 (CDC « Décors et cartes de combat en 3D », lot 0, DC-9).

Script unique, servi tel quel par la passerelle MCP au créateur d'univers, que son IA lance dans Blender :

    blender -b scene.blend --python export_carte3d.py -- --id map/crypte --grille 12x10 --distance 5 --unite ft \
        --sortie ./crypte --droits
    python export_carte3d.py --blend scene.blend ...          (module bpy installé par pip)

Scène de région (lot 4, DC-11) : `--region` exporte la carte de région ; `--decoupe --origine X,Y` découpe dans la scène
de région la zone d'une carte de combat en extérieur et l'enregistre comme une nouvelle scène à détailler, dont l'export
porte la place de la carte dans la région.

Il lit la scène, fixe la caméra (vue du dessus, orthographique, calée sur la grille) et l'éclairage (le même pour tous,
DC-6), rend une image par ambiance (DC-4) et un calque par état d'élément mobile (DC-5), tire de la scène les murs,
portes, fenêtres, lumières et hauteurs dans le modèle de rpg-codex (DC-7), contrôle ce qui se mesure (DC-14) et écrit
le paquet. Contrat du paquet : rpg-platform `docs/paquet-carte-3d.md`. Le kit ne contient aucun secret et n'accède pas
au réseau : le créateur envoie ensuite le paquet à la plateforme.

La première partie (noms, géométrie, contrôles, manifeste) n'utilise pas Blender ; la seconde pilote Blender.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import sys
import zipfile
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

KIT_VERSION = "1.1.0"
FORMAT = "rpg-carte-3d"
FORMAT_VERSION = 1
PREFIXES = ("wall", "window", "door", "light", "elev", "difficult", "prop", "gm")
AMBIANCES = ("jour", "crepuscule", "nuit", "souterrain")
ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
MAP_ID = re.compile(r"^map/[a-z0-9]+(?:[_-][a-z0-9]+)*$")
M_PER_FT = 0.3  # comme le moteur de règles (zones.meters_per_foot)
MAX_SIDE, MAX_PIXELS = 8192, 40_000_000  # limites d'une image de carte dans rpg-codex
MAX_WALLS, MAX_LIGHTS, MAX_ZONES = 5000, 500, 500
TOL = 0.1  # tolérance des contrôles, en fraction de case
DEFAULT_BRIGHT, DEFAULT_DIM = 4.0, 8.0  # rayons d'une torche, en cases
SCENE_PROP = "rpg_carte3d"  # propriété de la scène exportée : {"map_id", "level", "size_m"}
CUT_PROP = "rpg_decoupe"  # propriété d'une scène découpée : {"region", "origin_m", "region_m"}

Point = tuple[float, float]


# -- Partie sans Blender ------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Grid:
    cells_x: int
    cells_y: int
    distance: float  # distance d'une case, lue dans le module de règles de l'univers (DC-10)
    unit: str  # "ft" ou "m"
    px: int  # pixels par case de l'image rendue

    @property
    def cell_m(self) -> float:
        return self.distance * (M_PER_FT if self.unit == "ft" else 1.0)

    @property
    def width_m(self) -> float:
        return self.cells_x * self.cell_m

    @property
    def height_m(self) -> float:
        return self.cells_y * self.cell_m

    def frac(self, x: float, y: float) -> Point:
        """Point de la scène (mètres, origine en bas à gauche) → fractions de l'image (origine en haut à gauche)."""
        return round(x / self.width_m, 6), round((self.height_m - y) / self.height_m, 6)

    def feet(self, cells: float) -> float:
        return round(cells * (self.distance if self.unit == "ft" else self.distance / M_PER_FT), 2)


def parse_grid(text: str, distance: float, unit: str, px: int) -> Grid:
    m = re.fullmatch(r"(\d+)x(\d+)", text.strip())
    if not m or not 1 <= int(m[1]) <= 200 or not 1 <= int(m[2]) <= 200:
        raise ValueError("grille : LARGEURxHAUTEUR en cases, de 1 à 200 chacune (ex. 12x10)")
    if unit not in ("ft", "m") or not 0 < distance <= 1000:
        raise ValueError("distance d'une case > 0 et unité ft ou m (module de règles de l'univers)")
    cx, cy = int(m[1]), int(m[2])
    px = max(8, min(px, MAX_SIDE // max(cx, cy), int(math.sqrt(MAX_PIXELS / (cx * cy)))))
    return Grid(cx, cy, distance, unit, px)


def parse_name(name: str) -> tuple[str, str, str | None] | None:
    """`wall:w1` → ("wall", "w1", None) ; `door:d1@open` → ("door", "d1", "open") ; décor sans « : » → None."""
    if ":" not in name:
        return None
    prefix, rest = name.split(":", 1)
    if prefix in ("door", "prop") and "@" in rest:
        ident, state = rest.split("@", 1)
        return prefix, ident, state
    return prefix, rest, None


def centerline(corners: Sequence[Sequence[float]]) -> tuple[Point, Point]:
    """Axe long d'une boîte (8 coins de `bound_box` dans l'ordre de Blender, en coordonnées du monde), vu du dessus."""
    def mid(a: Sequence[float], b: Sequence[float]) -> Point:
        return (a[0] + b[0]) / 2, (a[1] + b[1]) / 2

    along_x = math.dist(corners[0][:2], corners[4][:2])
    along_y = math.dist(corners[0][:2], corners[3][:2])
    if along_x >= along_y:
        return mid(corners[0], corners[3]), mid(corners[4], corners[7])
    return mid(corners[0], corners[4]), mid(corners[3], corners[7])


def hull(points: Iterable[Sequence[float]]) -> list[Point]:
    """Enveloppe convexe (chaîne monotone), sens trigonométrique."""
    pts = sorted({(round(p[0], 6), round(p[1], 6)) for p in points})
    if len(pts) < 3:
        return pts

    def cross(o: Point, a: Point, b: Point) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list[Point] = []
    upper: list[Point] = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def point_segment(p: Point, a: Point, b: Point) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length2 = dx * dx + dy * dy
    t = 0.0 if length2 == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length2))
    return math.dist(p, (a[0] + t * dx, a[1] + t * dy))


def polygon_area(pts: Sequence[Sequence[float]]) -> float:
    return abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(pts, list(pts[1:]) + list(pts[:1])))) / 2


def _number(value: Any) -> float | None:
    """Nombre lu dans une propriété personnalisée ; None si ce n'en est pas un (texte, booléen, tableau)."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _flag(value: Any) -> bool | None:
    """Booléen lu dans une propriété personnalisée (vrai, faux, 0 ou 1) ; None pour un texte comme "false"."""
    if isinstance(value, bool):
        return value
    return bool(value) if isinstance(value, (int, float)) and value in (0, 1) else None


def visible(chain: Sequence[str], names: set[str] | None, hidden: set[str]) -> bool:
    """Un objet est-il rendu ? `chain` : son nom puis ceux de ses parents. names=None : image de base, tout sauf `hidden` ;
    sinon calque, seulement `names`. Le plus proche objet nommé (« : ») de la chaîne décide : un enfant nommé garde son
    rôle (aspect de mur d'une porte secrète rangé sous sa porte fermée, trésor MJ rangé dans un coffre)."""
    for name in chain:
        if names is not None and name in names:
            return True
        if name in hidden:
            return False
        if ":" in name:
            return names is None
    return names is None


def _hex(color: Sequence[float] | None) -> str | None:
    if color is None:
        return None
    return "#" + "".join("%02x" % max(0, min(255, round(c * 255))) for c in color[:3])


def _bbox(grid: Grid, corners: Sequence[Sequence[float]]) -> list[float]:
    xs = [c[0] for c in corners]
    ys = [c[1] for c in corners]
    x0, y0 = grid.frac(min(xs), max(ys))
    x1, y1 = grid.frac(max(xs), min(ys))
    return [max(0.0, x0), max(0.0, y0), min(1.0, x1), min(1.0, y1)]


def build(objects: Sequence[dict[str, Any]], grid: Grid, *, region: bool = False) -> dict[str, Any]:
    """Objets de la scène (relevés par `collect`, ou écrits à la main dans les tests) → données de la carte.

    Un objet : {"name", "corners" (8 coins du monde), "verts" (sommets x, y du monde), "props" (propriétés
    personnalisées), "color" (couleur d'une lumière Blender ou None), "location" (x, y, z), "top_area" (aire vue du
    dessus des faces tournées vers le haut, ou None), "parents" (noms des parents, du plus proche au plus lointain)}. Rien de ce que rpg-codex refuserait n'en sort : l'élément est
    retiré et signalé. Une carte de région (`region`) n'a pas besoin de murs.
    Retourne {"walls", "lights", "elevation_zones", "difficult_terrain", "layers", "base_hidden", "controls"}.
    """
    controls: list[dict[str, Any]] = []
    walls: list[dict[str, Any]] = []
    lights: list[dict[str, Any]] = []
    elevation: list[dict[str, Any]] = []
    difficult: list[dict[str, Any]] = []
    layers: list[dict[str, Any]] = []
    base_hidden: list[str] = []
    doors: dict[str, dict[str, dict[str, Any]]] = {}
    props: dict[str, dict[str, dict[str, Any]]] = {}
    seen: dict[str, set[str]] = {group: set() for group in ("walls", "lights", "elevation", "difficult", "gm", "prop")}
    segments: list[tuple[str, str, Point, Point]] = []  # (kind, id, a, b) en mètres, pour les contrôles

    def control(code: str, element: str | None = None, **detail: Any) -> None:
        controls.append({"code": code, "element": element, **({"detail": detail} if detail else {})})

    def fresh(group: str, ident: str, element: str) -> bool:
        if not ID.match(ident):
            control("id_invalide", element)
            return False
        if ident in seen[group]:
            control("id_double", element)
            return False
        seen[group].add(ident)
        return True

    def inside(element: str, pts: Iterable[Sequence[float]]) -> None:
        eps = TOL * grid.cell_m
        if any(p[0] < -eps or p[1] < -eps or p[0] > grid.width_m + eps or p[1] > grid.height_m + eps for p in pts):
            control("hors_carte", element)

    def clamp(v: float) -> float:
        return min(1.0, max(0.0, v))

    def seg_c(element: str, a: Point, b: Point) -> list[float] | None:
        """Segment en fractions, ramené dans la carte ; None (signalé) s'il n'a plus de longueur : rpg-codex le refuse."""
        inside(element, (a, b))
        (x0, y0), (x1, y1) = grid.frac(*a), grid.frac(*b)
        c = [clamp(x0), clamp(y0), clamp(x1), clamp(y1)]
        if (c[0], c[1]) == (c[2], c[3]):
            if not any(x["code"] == "hors_carte" and x["element"] == element for x in controls):
                control("valeur_invalide", element, field="c")
            return None
        return c

    def top(ob: dict[str, Any]) -> float | None:
        z = round(min(max(c[2] for c in ob["corners"]), 1000.0), 3)
        return z if z > 0 else None

    def add_layer(element: str, kind: str, ident: str, state: str | None, ob: dict[str, Any], *, visibility: str = "all",
                  secret: bool = False, initial: bool = True) -> None:
        """Calque d'un état ; retiré (signalé) si son emprise dans la carte est vide : Blender ne saurait pas le rendre."""
        inside(element, ob["corners"])
        bbox = _bbox(grid, ob["corners"])
        if bbox[0] >= bbox[2] or bbox[1] >= bbox[3]:
            if not any(x["code"] == "hors_carte" and x["element"] == element for x in controls):
                control("valeur_invalide", element, field="bbox")
            return
        layers.append({"element": element, "kind": kind, "id": ident, "state": state, "visibility": visibility,
                       "secret": secret, "initial": initial, "object": ob["name"], "bbox": bbox})

    def at(p: Point) -> list[float]:  # position en cases, origine en haut à gauche comme l'image
        return [round(p[0] / grid.cell_m, 2), round((grid.height_m - p[1]) / grid.cell_m, 2)]

    for ob in objects:
        parsed = parse_name(ob["name"])
        if parsed is None:
            continue
        prefix, ident, state = parsed
        if prefix not in PREFIXES:
            control("nom_inconnu", ob["name"])
            base_hidden.append(ob["name"])  # préfixe mal tapé (« mj: ») : peut-être un secret, jamais sur la base
            continue
        if prefix in ("door", "prop") and (state or ("closed" if prefix == "door" else "default")) in (
                doors if prefix == "door" else props).get(ident, {}):
            control("id_double", ob["name"])  # `door:d1` est déjà `door:d1@closed`, `prop:x` est `prop:x@default`
            base_hidden.append(ob["name"])
            continue
        if prefix == "door":
            doors.setdefault(ident, {})[state or "closed"] = ob
        elif prefix == "prop":
            base_hidden.append(ob["name"])  # jamais sur l'image de base, même mal nommé
            if ID.match(state or "default"):
                props.setdefault(ident, {})[state or "default"] = ob
            else:
                control("etat_invalide", f"prop:{ident}", state=state)
        elif prefix in ("wall", "window"):
            element = f"{prefix}:{ident}"
            if fresh("walls", ident, element):
                a, b = centerline(ob["corners"])
                c = seg_c(element, a, b)
                if c is None:
                    continue
                wall: dict[str, Any] = {"id": ident, "kind": prefix, "c": c}
                if (h := top(ob)) is not None:
                    wall["height"] = h
                walls.append(wall)
                segments.append((prefix, ident, a, b))
        elif prefix == "light":
            element = f"light:{ident}"  # lumière de Blender ou objet vide : rien à rendre, le décor rangé dessous reste
            if fresh("lights", ident, element):
                p = ob["props"]
                bright, dim = _number(p.get("bright", DEFAULT_BRIGHT)), _number(p.get("dim", DEFAULT_DIM))
                color = p.get("color") or _hex(ob.get("color"))
                on = p.get("on", True)
                if bright is None or dim is None or not 0 <= bright <= dim or dim <= 0 or grid.feet(dim) > 1000 or \
                        color is not None and not (isinstance(color, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", color)) \
                        or not (isinstance(on, bool) or on in (0, 1)):
                    control("lumiere_invalide", element)
                    continue
                x, y = ob["location"][0], ob["location"][1]
                inside(element, [(x, y)])
                fx, fy = grid.frac(x, y)
                lights.append({"id": ident, "x": clamp(fx), "y": clamp(fy), "bright": grid.feet(bright),
                               "dim": grid.feet(dim), "color": color.lower() if color else None, "on": bool(on)})
        else:  # elev, difficult, gm
            element = f"{prefix}:{ident}"
            if prefix == "gm":
                base_hidden.append(ob["name"])
                if fresh("gm", ident, element):
                    add_layer(element, "gm", ident, None, ob, visibility="gm")
                continue
            group = "elevation" if prefix == "elev" else "difficult"
            if not fresh(group, ident, element):
                continue
            contour = hull(ob["verts"] or [c[:2] for c in ob["corners"]])
            inside(element, contour)
            if len(contour) < 3 or len(contour) > 100:
                control("zone_invalide", element, points=len(contour))
                continue
            # Le kit prend l'enveloppe convexe : une zone en L doit être coupée en zones convexes. Sans faces (courbe,
            # arêtes seules), la forme ne se vérifie pas : zone refusée.
            if ob.get("top_area") is None:
                control("zone_invalide", element, faces=0)
                continue
            if polygon_area(contour) - ob["top_area"] > 0.05 * polygon_area(contour):
                control("zone_non_convexe", element)
                continue
            c = [clamp(v) for p in contour for v in grid.frac(*p)]
            if polygon_area(list(zip(c[::2], c[1::2]))) < 1e-6:  # seuil de rpg-codex
                control("zone_invalide", element, points=len(contour))
                continue
            if prefix == "elev":
                h = top(ob)
                if h is None:
                    control("zone_invalide", element, height=0)
                    continue
                elevation.append({"id": ident, "c": c, "height": h})
            else:
                difficult.append({"id": ident, "c": c})

    refused: list[tuple[str, dict[str, Any]]] = []
    for ident, states in sorted(doors.items()):
        element = f"door:{ident}"
        base_hidden += [ob["name"] for st, ob in states.items() if st != "wall"]
        if not fresh("walls", ident, element):
            if "wall" in states:  # porte refusée : son aspect de mur reste sur la base, un mur le double pour la vue
                refused.append((element, states["wall"]))
            continue
        merged: dict[str, Any] = {}
        for st in ("wall", "open", "closed"):  # l'état « fermée » l'emporte
            merged |= states.get(st, {}).get("props", {})
        flags = {k: _flag(merged[k]) for k in ("secret", "locked") if k in merged}
        for k, v in flags.items():
            if v is None:
                control("valeur_invalide", element, field=k)
        # L'état « mur » n'existe que pour une porte secrète ; un drapeau secret mal écrit compte comme secret.
        secret = "wall" in states or "secret" in flags and flags["secret"] is not False
        ref = states.get("closed") or states.get("wall") or next(iter(states.values()))
        a, b = centerline(ref["corners"])
        c = seg_c(element, a, b)
        if c is None:
            continue
        door: dict[str, Any] = {"id": ident, "kind": "door", "c": c,
                                "door": "locked" if flags.get("locked") else "closed"}
        if (h := top(ref)) is not None:
            door["height"] = h
        if secret:
            door |= {"secret": True, "discovered": False}
        if merged.get("dc") is not None:
            dc = _number(merged["dc"])
            if dc is None or dc != int(dc) or not 1 <= dc <= 40:
                control("valeur_invalide", element, field="dc")
            else:
                door["dc"] = int(dc)
        walls.append(door)
        segments.append(("door", ident, a, b))
        for st in ("closed", "open"):
            if st not in states:
                control("etat_manquant", element, state=st)
        if secret and "wall" not in states:
            control("porte_secrete_sans_mur", element)
        unknown = sorted(set(states) - {"closed", "open", "wall"})
        if unknown:
            control("etat_inconnu", element, states=unknown)
        for st in ("closed", "open"):
            if st in states:
                add_layer(element, "door", ident, st, states[st], secret=secret, initial=st == "closed")

    for element, ob in refused:  # après toutes les portes : un id généré ne prend jamais celui d'une vraie porte
        a, b = centerline(ob["corners"])
        c = seg_c(element, a, b)
        n = 1
        while f"mur-secret-{n}" in seen["walls"]:
            n += 1
        if c is not None:
            seen["walls"].add(f"mur-secret-{n}")
            walls.append({"id": f"mur-secret-{n}", "kind": "wall", "c": c} | (
                {"height": h} if (h := top(ob)) is not None else {}))
            segments.append(("wall", f"mur-secret-{n}", a, b))

    for ident, states in sorted(props.items()):
        element = f"prop:{ident}"
        if not fresh("prop", ident, element):
            continue
        initial = next((str(ob["props"]["state"]) for ob in states.values() if ob["props"].get("state") in states),
                       sorted(states)[0])
        # Ennemi à états rangé sous gm: : un seul état sous un élément MJ suffit à réserver tout l'élément au MJ.
        under_gm = any(name.startswith("gm:") for ob in states.values() for name in ob.get("parents", ()))
        for st, ob in sorted(states.items()):
            add_layer(element, "prop", ident, st, ob, initial=st == initial, visibility="gm" if under_gm else "all")

    if not walls and not region:
        control("aucun_mur")
    # Murs fermés : chaque extrémité touche un autre mur, une porte, une fenêtre ou le bord de la carte.
    eps = TOL * grid.cell_m
    for kind, ident, a, b in segments:
        for p in (a, b):
            border = min(p[0], p[1], grid.width_m - p[0], grid.height_m - p[1]) <= eps
            if not border and not any(point_segment(p, c, d) <= eps for k2, i2, c, d in segments
                                      if (k2, i2) != (kind, ident)):
                control("mur_ouvert", f"{kind}:{ident}", at=at(p))
        if kind == "door":
            for p in (a, b):
                gx, gy = p[0] / grid.cell_m, p[1] / grid.cell_m
                if abs(gx - round(gx)) > TOL or abs(gy - round(gy)) > TOL:
                    control("porte_non_alignee", f"door:{ident}", at=at(p))
                    break
    for name, items, cap in (("walls", walls, MAX_WALLS), ("lights", lights, MAX_LIGHTS),
                             ("elevation_zones", elevation, MAX_ZONES), ("difficult_terrain", difficult, MAX_ZONES)):
        if len(items) > cap:
            control("trop_d_elements", name, count=len(items), max=cap)
            del items[cap:]
    return {"walls": walls, "lights": lights, "elevation_zones": elevation, "difficult_terrain": difficult,
            "layers": layers, "base_hidden": sorted(set(base_hidden)), "controls": controls}


def cut_bbox(origin: Sequence[float], grid: Grid, region_m: Sequence[float]) -> list[float] | None:
    """Emprise sur l'image de la région d'une carte découpée à `origin` (mètres, coin sud-ouest dans la scène de région)
    et de la taille de `grid` : fractions [x0, y0, x1, y1], origine en haut à gauche ; None si elle sort de la région."""
    (ox, oy), (rw, rh) = origin, region_m
    if rw <= 0 or rh <= 0:
        return None
    eps = 1e-6
    x0, x1 = ox / rw, (ox + grid.width_m) / rw
    y0, y1 = (rh - oy - grid.height_m) / rh, (rh - oy) / rh
    if x0 < -eps or y0 < -eps or x1 > 1 + eps or y1 > 1 + eps:
        return None
    return [round(min(1.0, max(0.0, v)), 6) for v in (x0, y0, x1, y1)]


def region_link(cut: dict[str, Any] | None, grid: Grid, data: dict[str, Any]) -> dict[str, Any] | None:
    """Lien d'une scène découpée vers sa région, avec l'emprise de la grille réellement exportée."""
    if not cut:
        return None
    bbox = cut_bbox(cut["origin_m"], grid, cut["region_m"])
    if bbox is None:
        data["controls"].append({"code": "decoupe_hors_region", "element": None,
                                 "detail": {"region": cut["region"], "origin_m": list(cut["origin_m"])}})
        return None
    return {"map_id": cut["region"], "bbox": bbox}


def outside(corners: Sequence[Sequence[float]], x0: float, y0: float, x1: float, y1: float) -> bool:
    """Boîte (coins du monde) entièrement hors du rectangle [x0, x1] × [y0, y1], vu du dessus."""
    xs, ys = [c[0] for c in corners], [c[1] for c in corners]
    return max(xs) < x0 or min(xs) > x1 or max(ys) < y0 or min(ys) > y1


def layer_file(ambiance: str, layer: dict[str, Any]) -> str:
    """`calques/<ambiance>/<type>.<id>[.<état>].png` : le point n'entre ni dans un id ni dans un état, pas de collision."""
    state = f".{layer['state']}" if layer["state"] else ""
    return f"calques/{ambiance}/{layer['kind']}.{layer['id']}{state}.png"


def all_controls(data: dict[str, Any], rights: bool) -> list[dict[str, Any]]:
    return list(data["controls"]) + ([] if rights else [{"code": "droits_non_declares", "element": None}])


def manifest(*, map_id: str, names: dict[str, str], grid: Grid, ambiances: Sequence[str], data: dict[str, Any],
             files: dict[str, str], rights: bool, blender: str, level: str = "place",
             region: dict[str, Any] | None = None) -> dict[str, Any]:
    """Manifeste `carte.json` ; `files` donne le sha256 de chaque fichier écrit (chemin relatif au paquet)."""
    def ref(path: str) -> dict[str, str]:
        return {"file": path, "sha256": files[path]}

    controls = all_controls(data, rights)
    layers = [{k: layer[k] for k in ("element", "kind", "id", "state", "visibility", "secret", "initial", "bbox")}
              | {"files": {a: ref(layer_file(a, layer)) for a in ambiances}} for layer in data["layers"]]
    doc = {
        "format": FORMAT, "version": FORMAT_VERSION,
        "kit": {"version": KIT_VERSION, "blender": blender},
        "map": {"id": map_id, "name": names} | ({"level": level} if level != "place" else {}),
        "grid": {"cells": [grid.cells_x, grid.cells_y], "cell_px": grid.px, "distance_per_cell": grid.distance,
                 "unit": grid.unit, "cell_m": round(grid.cell_m, 4)},
        "image": {"width": grid.cells_x * grid.px, "height": grid.cells_y * grid.px},
        "ambiances": [{"name": a} | ref(f"ambiances/{a}.webp") for a in ambiances],
        "layers": layers,
        "walls": data["walls"], "lights": data["lights"], "elevation_zones": data["elevation_zones"],
        "difficult_terrain": data["difficult_terrain"], "wall_height": 3,
        "scene": ref("scene.blend") | {"visibility": "gm"},
        "control_render": ref("controle.png") | {"visibility": "gm"},
        "rights": {"declared": rights},
        "controls": controls,
    }
    if region is not None:
        doc["region"] = region
    return doc


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def report(controls: Sequence[dict[str, Any]]) -> str:
    if not controls:
        return "Contrôles : rien à signaler."
    return "Contrôles (à corriger puis réexporter ; l'export n'est pas bloqué) :\n" + "\n".join(
        f"- {c['code']} {c['element'] or ''} {json.dumps(c.get('detail', {}), ensure_ascii=False)}" for c in controls)


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    argv = list(argv[argv.index("--") + 1:] if "--" in argv else argv[1:])
    ap = argparse.ArgumentParser(prog="export_carte3d.py", description="Kit d'export des cartes 3D de JDR 4.0")
    ap.add_argument("--id", help="identifiant de la carte, map/<slug> (sauf avec --decoupe)")
    ap.add_argument("--nom-fr")
    ap.add_argument("--nom-en")
    ap.add_argument("--grille", required=True, help="LARGEURxHAUTEUR en cases, ex. 12x10")
    ap.add_argument("--distance", type=float, required=True, help="distance d'une case (module de règles)")
    ap.add_argument("--unite", choices=("ft", "m"), required=True, help="unité de la distance (module de règles)")
    ap.add_argument("--px", type=int, default=100, help="pixels par case (100 par défaut)")
    ap.add_argument("--ambiances", help="parmi " + ",".join(AMBIANCES) + " (jour,crepuscule,nuit par défaut ; jour "
                    "pour une région)")
    ap.add_argument("--echantillons", type=int, default=32, help="échantillons Cycles (32 par défaut)")
    ap.add_argument("--sortie", required=True,
                    help="dossier du paquet (ou du rendu de contrôle) ; avec --decoupe, fichier .blend de la découpe")
    ap.add_argument("--region", action="store_true", help="scène de région : carte de région de la Carte du monde")
    ap.add_argument("--decoupe", action="store_true",
                    help="découper dans la scène de région (exportée avec --region) la zone de la grille à --origine")
    ap.add_argument("--origine", help="avec --decoupe : X,Y en mètres du coin sud-ouest de la zone dans la région")
    ap.add_argument("--controle", action="store_true", help="rendu de contrôle seulement, sans paquet")
    ap.add_argument("--droits", action="store_true",
                    help="le créateur déclare que modèles et textures sont à lui ou libres de droits (DC-22)")
    ap.add_argument("--zip", action="store_true", help="écrire aussi <sortie>.zip")
    ap.add_argument("--blend", help="scène à ouvrir (module bpy ; avec blender -b, passer la scène à Blender)")
    args = ap.parse_args(argv)
    if args.decoupe:
        if args.region or args.controle:
            ap.error("--decoupe ne se combine ni avec --region ni avec --controle")
        m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*", args.origine or "")
        if not m:
            ap.error("--origine : X,Y en mètres (ex. 1200,800)")
        args.origine = (float(m[1]), float(m[2]))
        if not args.sortie.endswith(".blend"):
            ap.error("--sortie : fichier .blend de la scène découpée")
    elif args.origine is not None:
        ap.error("--origine va avec --decoupe")
    if not args.decoupe and not (args.id and MAP_ID.match(args.id)):
        ap.error("--id : map/<slug> (minuscules, chiffres, - ou _)")
    if args.ambiances is None:
        args.ambiances = "jour" if args.region else "jour,crepuscule,nuit"
    args.ambiances = [a for a in args.ambiances.split(",") if a]
    if not args.ambiances or any(a not in AMBIANCES for a in args.ambiances) or len(set(args.ambiances)) != len(
            args.ambiances):
        ap.error("--ambiances : " + ",".join(AMBIANCES))
    try:
        args.grid = parse_grid(args.grille, args.distance, args.unite, args.px)
    except ValueError as exc:
        ap.error(str(exc))
    return args


# -- Partie Blender -----------------------------------------------------------------------------------------------------

# Éclairage fixe du kit (DC-6) : soleil haut venu du nord-ouest (ombres courtes vers le bas à droite), ciel d'ambiance.
LIGHTING: dict[str, dict[str, Any]] = {
    "jour": {"sun": (3.0, (1.0, 0.98, 0.94), 75), "sky": ((0.60, 0.65, 0.72), 0.6)},
    "crepuscule": {"sun": (1.8, (1.0, 0.62, 0.38), 62), "sky": ((0.45, 0.36, 0.46), 0.35)},
    "nuit": {"sun": (0.6, (0.55, 0.65, 1.0), 70), "sky": ((0.10, 0.12, 0.22), 0.3)},
    "souterrain": {"sun": None, "sky": ((0.36, 0.31, 0.26), 0.3)},
}
OVERLAY = {"wall": (0.9, 0.1, 0.1), "window": (0.2, 0.5, 1.0), "door": (0.1, 0.8, 0.2), "secret": (0.9, 0.2, 0.9)}


def collect(bpy: Any) -> list[dict[str, Any]]:
    from mathutils import Vector  # fourni par Blender
    out = []
    for ob in bpy.context.scene.objects:
        if ":" not in ob.name:
            continue
        mw = ob.matrix_world
        corners = [tuple(mw @ Vector(c)) for c in ob.bound_box]
        verts = [tuple((mw @ v.co)[:2]) for v in ob.data.vertices] if ob.type == "MESH" else []
        props = {k: (v if isinstance(v, (int, float, str, bool)) else str(v)) for k, v in ob.items()
                 if not k.startswith("_")}
        color = tuple(ob.data.color) if ob.type == "LIGHT" else None
        top_area = None
        if ob.type == "MESH" and ob.data.polygons:  # aire vue du dessus, pour repérer une zone concave
            normal = mw.to_3x3().inverted_safe().transposed()
            top_area = sum(polygon_area([(mw @ ob.data.vertices[i].co)[:2] for i in poly.vertices])
                           for poly in ob.data.polygons if (normal @ poly.normal).z > 0.1)
        parents, up = [], ob.parent
        while up is not None:
            parents.append(up.name)
            up = up.parent
        out.append({"name": ob.name, "parents": parents, "corners": corners, "verts": verts, "props": props, "color": color,
                    "location": tuple(mw.translation), "top_area": top_area})
    return out


class Stage:
    """Caméra, soleil et ciel du kit, ajoutés pour le rendu puis retirés ; lumières du créateur coupées au rendu."""

    def __init__(self, bpy: Any, grid: Grid, samples: int) -> None:
        self.bpy, self.grid = bpy, grid
        scene = bpy.context.scene
        self.saved = {ob.name: ob.hide_render for ob in scene.objects}
        self.world = scene.world
        r = scene.render
        r.engine = "CYCLES"
        scene.cycles.samples = samples
        try:
            scene.cycles.use_denoising = True
        except (AttributeError, TypeError):
            pass
        r.resolution_x, r.resolution_y, r.resolution_percentage = grid.cells_x * grid.px, grid.cells_y * grid.px, 100
        r.pixel_aspect_x = r.pixel_aspect_y = 1
        scene.view_settings.view_transform = "Standard"
        cam_data = bpy.data.cameras.new("rpg-kit-camera")
        cam_data.type, cam_data.ortho_scale = "ORTHO", max(grid.width_m, grid.height_m)
        cam_data.sensor_fit, cam_data.clip_start, cam_data.clip_end = "AUTO", 0.1, 2000
        self.camera = bpy.data.objects.new("rpg-kit-camera", cam_data)
        self.camera.location = (grid.width_m / 2, grid.height_m / 2, 500)
        scene.collection.objects.link(self.camera)
        scene.camera = self.camera
        self.sun = bpy.data.objects.new("rpg-kit-soleil", bpy.data.lights.new("rpg-kit-soleil", "SUN"))
        scene.collection.objects.link(self.sun)
        self.sky = bpy.data.worlds.new("rpg-kit-ciel")
        if self.sky.node_tree is None:
            self.sky.use_nodes = True
        scene.world = self.sky
        for ob in scene.objects:
            if ob.type == "LIGHT" and ob not in (self.sun,):
                ob.hide_render = True

    def ambiance(self, name: str) -> None:
        cfg = LIGHTING[name]
        bg = self.sky.node_tree.nodes["Background"]
        bg.inputs[0].default_value = (*cfg["sky"][0], 1.0)
        bg.inputs[1].default_value = cfg["sky"][1]
        if cfg["sun"] is None:
            self.sun.hide_render = True
            return
        strength, color, elevation = cfg["sun"]
        self.sun.hide_render = False
        self.sun.data.energy, self.sun.data.color = strength, color
        self.sun.rotation_euler = (math.radians(90 - elevation), 0.0, math.radians(-135))

    def show(self, names: set[str] | None, hidden: set[str]) -> None:
        """Rend les objets choisis par `visible` (image de base, ou calque des objets `names`)."""
        def chain(ob: Any) -> list[str]:
            out = []
            while ob is not None:
                out.append(ob.name)
                ob = ob.parent
            return out

        for ob in self.bpy.context.scene.objects:
            if ob.type in ("LIGHT", "CAMERA"):
                continue
            ob.hide_render = not visible(chain(ob), names, hidden)

    def render(self, path: str, fmt: str, transparent: bool, border: Sequence[float] | None = None) -> None:
        scene = self.bpy.context.scene
        r = scene.render
        r.film_transparent = transparent
        r.image_settings.file_format = fmt
        r.image_settings.color_mode = "RGBA" if transparent else "RGB"
        if fmt == "WEBP":
            r.image_settings.quality = 90
        r.use_border = r.use_crop_to_border = border is not None
        if border is not None:  # bbox en fractions, origine en haut à gauche → bord de Blender, origine en bas
            x0, y0, x1, y1 = border
            r.border_min_x, r.border_max_x = x0, x1
            r.border_min_y, r.border_max_y = 1 - y1, 1 - y0
        os.makedirs(os.path.dirname(path), exist_ok=True)
        r.filepath = path
        self.bpy.ops.render.render(write_still=True)

    def close(self) -> None:
        scene = self.bpy.context.scene
        scene.world = self.world
        for ob in (self.camera, self.sun):
            self.bpy.data.objects.remove(ob, do_unlink=True)
        self.bpy.data.worlds.remove(self.sky)
        for ob in scene.objects:
            if ob.name in self.saved:
                ob.hide_render = self.saved[ob.name]


def strip_png_text(path: str) -> None:
    """Retire les blocs texte d'un PNG (Blender y écrit le chemin du .blend du créateur) ; pixels et autres blocs intacts."""
    with open(path, "rb") as f:
        data = f.read()
    head, i, kept = data[:8], 8, []
    while i + 12 <= len(data):
        size = int.from_bytes(data[i:i + 4], "big")
        if data[i + 4:i + 8] not in (b"tEXt", b"iTXt", b"zTXt"):
            kept.append(data[i:i + 12 + size])
        i += 12 + size
    if len(b"".join(kept)) + 8 != len(data):
        with open(path, "wb") as f:
            f.write(head + b"".join(kept))


def draw_overlay(bpy: Any, path: str, grid: Grid, data: dict[str, Any]) -> None:
    """Rendu de contrôle (DC-13) : grille, murs, portes (secrètes à part), fenêtres et lumières tracés sur l'image."""
    import numpy as np  # fourni avec Blender
    img = bpy.data.images.load(path)
    w, h = img.size
    px = np.array(img.pixels[:], dtype=np.float32).reshape(h, w, 4)

    def put(x: float, y: float, color: Sequence[float], size: int) -> None:
        col, row = int(x * (w - 1)), int((1 - y) * (h - 1))  # fractions (haut à gauche) → lignes de Blender (bas)
        px[max(0, row - size):row + size + 1, max(0, col - size):col + size + 1, :3] = color

    def line(c: Sequence[float], color: Sequence[float], size: int) -> None:
        n = max(2, int(math.dist((c[0] * w, c[1] * h), (c[2] * w, c[3] * h)) * 2))
        for i in range(n + 1):
            t = i / n
            put(c[0] + (c[2] - c[0]) * t, c[1] + (c[3] - c[1]) * t, color, size)

    for i in range(grid.cells_x + 1):
        px[:, min(w - 1, i * grid.px), :3] *= 0.55
    for j in range(grid.cells_y + 1):
        px[min(h - 1, j * grid.px), :, :3] *= 0.55
    for wall in data["walls"]:
        key = "secret" if wall.get("secret") else wall["kind"]
        line(wall["c"], OVERLAY[key], 1)
    for light in data["lights"]:
        for d in range(-6, 7):
            put(light["x"] + d / w, light["y"], (1.0, 0.85, 0.1), 0)
            put(light["x"], light["y"] + d / h, (1.0, 0.85, 0.1), 0)
    img.pixels[:] = px.ravel()
    img.filepath_raw, img.file_format = path, "PNG"
    img.save()
    bpy.data.images.remove(img)


def export(bpy: Any, args: argparse.Namespace) -> int:
    if args.blend:
        bpy.ops.wm.open_mainfile(filepath=os.path.abspath(args.blend))
    grid: Grid = args.grid
    out = os.path.abspath(args.sortie)
    os.makedirs(out, exist_ok=True)
    scene = bpy.context.scene
    data = build(collect(bpy), grid, region=args.region)
    cut = None if args.region else _json_prop(scene, CUT_PROP)
    region = region_link(cut, grid, data)
    hidden = set(data["base_hidden"])
    if not args.controle:
        # La scène conservée dit ce qu'elle est : une découpe ultérieure y lit l'étendue de la région.
        scene[SCENE_PROP] = json.dumps({"map_id": args.id, "level": "region" if args.region else "place",
                                        "size_m": [grid.width_m, grid.height_m]})  # ambiances/ et calques/ appartiennent au kit (guide) ; rien d'autre n'est effacé
        for old in ("ambiances", "calques"):
            shutil.rmtree(os.path.join(out, old), ignore_errors=True)
        try:
            bpy.ops.file.pack_all()  # textures dans la scène conservée (DC-3)
        except RuntimeError as exc:
            data["controls"].append({"code": "textures_non_emballees", "element": None, "detail": {"error": str(exc)}})
        bpy.ops.wm.save_as_mainfile(filepath=os.path.join(out, "scene.blend"), copy=True, compress=True)
        if os.path.exists(os.path.join(out, "scene.blend1")):  # copie de sauvegarde de Blender, hors du paquet
            os.remove(os.path.join(out, "scene.blend1"))
    stage = Stage(bpy, grid, args.echantillons)
    written = []  # PNG écrits par cet export : les seuls nettoyés, le reste du dossier n'est pas au kit
    try:
        # Rendu de contrôle : tout ce que voit le MJ, éléments dans leur état initial.
        initial = {layer["object"] for layer in data["layers"] if layer["initial"]}
        stage.ambiance("jour")
        stage.show(None, hidden - initial)
        control_path = os.path.join(out, "controle.png")
        stage.render(control_path, "PNG", False)
        draw_overlay(bpy, control_path, grid, data)
        written.append(control_path)
        if not args.controle:
            for amb in args.ambiances:
                stage.ambiance(amb)
                stage.show(None, hidden)  # DC-18, DC-19 : ni porte, ni élément mobile, ni élément MJ sur la base
                stage.render(os.path.join(out, "ambiances", f"{amb}.webp"), "WEBP", False)
                for layer in data["layers"]:
                    stage.show({layer["object"]}, hidden)
                    layer_path = os.path.join(out, layer_file(amb, layer))
                    stage.render(layer_path, "PNG", True, layer["bbox"])
                    written.append(layer_path)
    finally:
        stage.close()
    for path in written:  # visibles des joueurs : aucun chemin de la machine du créateur
        strip_png_text(path)
    print(report(data["controls"] if args.controle else all_controls(data, args.droits)))
    if args.controle:
        print(f"Rendu de contrôle : {os.path.join(out, 'controle.png')}")
        return 0
    listed = ["scene.blend", "controle.png"] + [f"ambiances/{a}.webp" for a in args.ambiances] + [
        layer_file(a, layer) for a in args.ambiances for layer in data["layers"]]
    files = {path: sha256(os.path.join(out, path)) for path in listed}
    names = {"fr": args.nom_fr or args.id.split("/", 1)[1], "en": args.nom_en or args.nom_fr or args.id.split("/", 1)[1]}
    doc = manifest(map_id=args.id, names=names, grid=grid, ambiances=args.ambiances, data=data, files=files,
                   rights=args.droits, blender=bpy.app.version_string, level="region" if args.region else "place",
                   region=region)
    with open(os.path.join(out, "carte.json"), "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
    if args.zip:
        with zipfile.ZipFile(out + ".zip", "w", zipfile.ZIP_DEFLATED) as z:
            for path in ["carte.json", *listed]:
                z.write(os.path.join(out, path), path)
    print(f"Paquet écrit : {out}" + (f" et {out}.zip" if args.zip else ""))
    return 0


def _json_prop(scene: Any, key: str) -> dict[str, Any] | None:
    try:
        value = json.loads(scene.get(key) or "null")
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def decoupe(bpy: Any, args: argparse.Namespace) -> int:
    """Découpe (DC-11) : la zone de la grille à `--origine` dans la scène de région devient une nouvelle scène, qui va de
    (0, 0) à la taille de la grille comme toute carte de combat. Les objets entièrement hors de la zone (à deux cases
    près) sont retirés, les autres déplacés ; la scène de région n'est pas modifiée sur le disque."""
    if args.blend:
        bpy.ops.wm.open_mainfile(filepath=os.path.abspath(args.blend))
    scene = bpy.context.scene
    meta = _json_prop(scene, SCENE_PROP)
    if not meta or meta.get("level") != "region":
        print("Erreur : ouvrez la scène d'une région exportée avec --region (scene.blend de son paquet).")
        return 2
    grid: Grid = args.grid
    ox, oy = args.origine
    if cut_bbox((ox, oy), grid, meta["size_m"]) is None:
        print(f"Erreur : la zone de {grid.width_m:g} × {grid.height_m:g} m à ({ox:g}, {oy:g}) sort de la région "
              f"({meta['size_m'][0]:g} × {meta['size_m'][1]:g} m).")
        return 2
    from mathutils import Vector  # fourni par Blender
    margin = 2 * grid.cell_m
    box = (ox - margin, oy - margin, ox + grid.width_m + margin, oy + grid.height_m + margin)

    def away(ob: Any) -> bool:
        corners = [tuple(ob.matrix_world @ Vector(c)) for c in ob.bound_box]
        return outside(corners, *box) and all(away(child) for child in ob.children)

    removed = [ob for ob in scene.objects if ob.parent is None and away(ob)]
    for ob in removed:
        for child in ob.children_recursive:
            bpy.data.objects.remove(child, do_unlink=True)
        bpy.data.objects.remove(ob, do_unlink=True)
    for ob in scene.objects:
        if ob.parent is None:
            ob.location.x -= ox
            ob.location.y -= oy
    scene[CUT_PROP] = json.dumps({"region": meta["map_id"], "origin_m": [ox, oy], "region_m": meta["size_m"]})
    del scene[SCENE_PROP]
    out = os.path.abspath(args.sortie)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    bpy.ops.wm.save_as_mainfile(filepath=out, copy=True, compress=True)
    print(f"Scène découpée : {out} ({len(removed)} objets hors de la zone retirés). Détaillez-la, puis exportez-la "
          f"avec --grille {grid.cells_x}x{grid.cells_y} --distance {grid.distance:g} --unite {grid.unit}.")
    return 0


def main(argv: Sequence[str]) -> int:
    args = parse_args(argv)
    import bpy  # Blender (blender -b … --python) ou module bpy
    if bpy.app.version < (5, 0, 0):
        print(f"Attention : kit vérifié avec Blender 5.3, version {bpy.app.version_string} non vérifiée.")
    return decoupe(bpy, args) if args.decoupe else export(bpy, args)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
