"""Guide de construction des cartes 3D et kit d'export (CDC « Décors et cartes de combat en 3D », lot 0, DC-8 à DC-13).

Servis au créateur d'univers par la passerelle MCP (profil créateur) : ressources `rpg://guide/cartes-3d/{fr,en}` et
`rpg://kit/cartes-3d/export_carte3d.py`, et outil `creator_get_map_3d_kit` pour les clients qui ne lisent pas les
ressources. Le kit est le fichier `kit_carte3d.py`, servi tel quel ; le contrat du paquet est dans rpg-platform
(`docs/paquet-carte-3d.md`).
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from rpg_gm_agents import kit_carte3d

GUIDE_URI = "rpg://guide/cartes-3d"
KIT_URI = "rpg://kit/cartes-3d/export_carte3d.py"
KIT_FILENAME = "export_carte3d.py"
LANGS = ("fr", "en")

TITLE = {"fr": "Guide de construction des cartes 3D", "en": "3D map building guide"}

TEXT = {"fr": """# Guide de construction des cartes 3D

Pour l'IA du créateur d'univers qui a Blender. Vous construisez la carte en 3D dans le Blender du créateur, vous
regardez un rendu de contrôle à chaque étape, puis vous exportez avec le kit de la plateforme
(`{kit_uri}`, version {kit_version}). La plateforme ne fait aucun calcul 3D : elle reçoit le paquet exporté. Sans Blender,
les cartes restent en 2D (images générées, imports, murs détectés ou dessinés) : rien ne change.

## 1. Préparer
- Blender 5.3 (kit vérifié avec cette version ; les plus anciennes ne le sont pas), ou le module Python `bpy` 5.3.
- Rendu Cycles, sur le processeur si besoin : pas de carte graphique obligatoire.
- Téléchargez le kit (ressource `{kit_uri}` ou outil `creator_get_map_3d_kit`) et enregistrez-le sous
  `{kit_filename}` sans le modifier : il fixe la caméra et l'éclairage pour que toutes les cartes se ressemblent.

## 2. Échelle et grille
- 1 unité Blender = 1 mètre.
- La distance d'une case vient du module de règles de l'univers (`zones.default_cell_feet`, 5 pieds en D&D 5e et en
  Starfinder 2e) : passez-la au kit avec `--distance` et `--unite` (`ft` ou `m`). Une case de 5 pieds mesure 1,5 m
  (1 pied = 0,3 m, comme le moteur de règles).
- Une carte de L × H cases va de l'origine (0, 0) à (L × case, H × case), vers +X (est) et +Y (nord). Le coin en haut à
  gauche de l'image est le nord-ouest.
- Posez les murs sur les lignes de la grille et les portes d'un nœud de la grille à un autre.

## 3. Nommer les objets
Le kit ne lit que les noms. Tout objet sans « : » dans son nom est du décor fixe, rendu sur l'image de base. Un enfant
sans nom suit son parent : un coffre de plusieurs pièces se range sous un seul objet nommé. Un enfant nommé (un trésor
`gm:` rangé dans un coffre) garde son propre rôle. Un objet au préfixe inconnu n'est jamais rendu sur l'image de base. « Ranger » veut dire la parenté de Blender
(Parent), pas une contrainte *Child Of*. Un élément `prop:` rangé sous un `gm:` (ennemi à états) est réservé au MJ.

| Nom | Sens | Propriétés personnalisées |
|---|---|---|
| `wall:<id>` | mur : une boîte droite, le kit prend son axe long ; hauteur = haut de la boîte | — |
| `window:<id>` | fenêtre : bloque le passage, pas la vue | — |
| `door:<id>@closed`, `door:<id>@open` | porte, un objet par état ; `@closed` donne la position | sur `@closed` : `locked` (booléen), `dc` (1 à 40) |
| `door:<id>@wall` | porte secrète : son aspect de mur ordinaire, **même matériau que le mur voisin** | sur `@closed` : `secret` = vrai, `dc` |
| `light:<id>` | lumière de jeu (torche, braséro) : calculée en direct par la table, jamais rendue | `bright`, `dim` en cases (4 et 8 par défaut), `on` |
| `elev:<id>` | zone en hauteur (estrade, toit) : maillage avec faces, **convexe** (coupez une zone en L en plusieurs) ; altitude = haut de l'objet | — |
| `difficult:<id>` | terrain difficile, **convexe** comme les zones en hauteur | — |
| `prop:<id>@<état>` | élément mobile (coffre, rocher, mur destructible), un objet par état | `state` : état initial |
| `gm:<id>` | piège, trésor, ennemi : calque réservé au MJ, jamais sur l'image de base | — |

`<id>` et `<état>` : minuscules, chiffres et tirets, 40 caractères au plus ; `<id>` unique par liste (murs, fenêtres et
portes ensemble).
Attention aux copies de Blender (`wall:a.001`, `door:d1@wall.001`) : renommez-les, une porte secrète mal nommée
laisserait voir son passage.

## 4. Caméra, éclairage, ambiances
Le kit ajoute sa caméra (vue du dessus, orthographique, calée sur la grille), son soleil et son ciel, et coupe les autres
lumières au rendu : n'en ajoutez pas pour éclairer la carte. Il rend une image complète par ambiance : `jour`,
`crepuscule`, `nuit`, et `souterrain` si le lieu s'y prête (`--ambiances jour,crepuscule,nuit,souterrain`).

## 5. Principes de carte
- **Combat : la lisibilité avant la beauté.** Un sol nettement distinct des murs (sol clair et mat, haut des murs
  sombre), du décor aligné sur la grille, pas de grand objet qui cache des cases sans raison, un point d'intérêt qui
  attire l'œil (autel, feu, statue).
- **Région :** un repère visible de loin, une rivière ou une route qui guide le regard, le relief lointain qui se perd
  dans la brume.

## 6. Secrets
- Une porte secrète ou une pièce cachée a un état `@wall` **rendu comme un mur ordinaire** : c'est lui qui est sur
  l'image de base. Sa version découverte (`@closed`, `@open`) est un calque envoyé aux joueurs après la découverte.
- Pièges, trésors et ennemis sont des objets `gm:` : jamais dans le décor fixe.
- Seule la porte est cachée : l'intérieur d'une pièce cachée reste sur l'image de base, c'est le brouillard de la
  table qui le masque aux joueurs.
- Le fichier de la scène n'est remis qu'au MJ et au créateur.

## 7. Rendu de contrôle, à chaque étape
```
blender -b scene.blend --python {kit_filename} -- --id map/<slug> --grille <L>x<H> --distance 5 --unite ft \\
    --sortie ./controle --controle
```
`at` donne une position en cases, depuis le coin en haut à gauche de l'image. Regardez `controle.png` : la grille, les murs (rouge), les fenêtres (bleu), les portes (vert), les portes secrètes
(violet) et les lumières (croix jaunes) sont tracés sur la scène, éléments MJ compris. Lisez aussi les contrôles
affichés, corrigez, recommencez.

## 8. Exporter
```
blender -b scene.blend --python {kit_filename} -- --id map/<slug> --nom-fr "<nom>" --nom-en "<name>" \\
    --grille <L>x<H> --distance 5 --unite ft --sortie ./<slug> --droits --zip
```
Avec le module `bpy` : `python {kit_filename} --blend scene.blend --id …` (mêmes options).
`--droits` : le créateur déclare que les modèles et textures utilisés sont à lui ou libres de droits ; demandez-le-lui.
Autres options : `--px` (pixels par case, 100 par défaut), `--echantillons` (32 par défaut), `--ambiances`. Les dossiers `ambiances/` et `calques/` de la sortie appartiennent au kit : ils sont refaits à chaque
export.

Contrôles signalés, sans bloquer l'export :

| Code | Sens |
|---|---|
| `mur_ouvert` | une extrémité de mur, porte ou fenêtre ne touche rien (ni autre mur, ni bord de la carte) |
| `porte_non_alignee` | une porte ne va pas d'un nœud de la grille à un autre |
| `etat_manquant`, `etat_inconnu`, `etat_invalide` | porte sans `@closed` ou `@open`, état inconnu ou mal nommé |
| `porte_secrete_sans_mur` | porte secrète sans son état `@wall` : l'image de base montrerait le passage |
| `hors_carte` | élément hors de la grille (un mur entièrement dehors est retiré) |
| `id_invalide`, `id_double`, `nom_inconnu` | nom à corriger (`door:d1` vaut déjà `door:d1@closed`) |
| `zone_non_convexe` | zone en hauteur ou terrain difficile concave : retirée, à couper en zones convexes |
| `lumiere_invalide`, `valeur_invalide`, `zone_invalide`, `aucun_mur`, `trop_d_elements` | propriété ou donnée à corriger (l'élément ou la valeur est retiré) |
| `droits_non_declares`, `textures_non_emballees` | déclaration ou textures manquantes |
| `decoupe_hors_region` | la grille exportée d'une carte découpée sort de la région : lien vers la région retiré |

## 9. Région et cartes de combat en extérieur
- **Une scène de région** (relief, rivières, forêts, routes, villes) donne la carte de région de la Carte du monde.
  Construisez-la comme une carte, avec une grille grossière (cases de 100 m par exemple, `--unite m`), puis exportez-la
  avec `--region` : une ambiance `jour` suffit, elle n'a pas besoin de murs.
```
blender -b region.blend --python {kit_filename} -- --id map/<region> --nom-fr "<nom>" --nom-en "<name>" --region \
    --grille 40x30 --distance 100 --unite m --sortie ./<region> --droits --zip
```
- **Une carte de combat en extérieur** (clairière, gué, col) est découpée dans la scène de région, pour garder la
  géographie : ouvrez le `scene.blend` du paquet de la région (le kit y a noté l'étendue de la région), choisissez le coin
  sud-ouest de la zone en mètres et la grille de combat, puis découpez :
```
blender -b <region>/scene.blend --python {kit_filename} -- --decoupe --origine 1200,800 \
    --grille 20x16 --distance 5 --unite ft --sortie ./<lieu>.blend
```
  Le kit retire les objets entièrement hors de la zone, ramène la zone à l'origine et enregistre `<lieu>.blend`, sans
  toucher à la scène de région. Détaillez cette nouvelle scène (arbres, rochers, ruisseau, murs), faites vos rendus de
  contrôle, puis exportez-la comme une carte de combat, **avec la même grille** : le paquet porte la place de la carte
  sur la carte de région, que la plateforme vérifie. Envoyez la région avant ses cartes découpées. La découpe déplace
  les objets sans parent et ce qui leur est rangé (Parent) : un objet tenu par une contrainte *Child Of* ou une
  instance de collection placée à la main est à vérifier au rendu de contrôle.
- **Les intérieurs** (donjons, bâtiments, grottes) ont leurs **propres scènes**, jamais découpées dans la région.
- Principes de la carte de région : au § 5.

## 10. Le paquet
Le dossier `<slug>` (et `<slug>.zip`) contient `carte.json`, `ambiances/<ambiance>.webp`,
`calques/<ambiance>/<type>.<id>[.<état>].png`, `scene.blend` (textures emballées) et `controle.png`. `carte.json`
donne la grille, les murs, portes, fenêtres, lumières et hauteurs dans le modèle des cartes de la plateforme, la
place de chaque calque, le sha256 de chaque fichier et les contrôles.

Pour l'envoyer à l'univers, ne lisez jamais le zip et ne le passez pas en base64 : appelez `creator_import_map_3d`
(options : `expected_revision` pour remplacer une carte existante, `visibility`), puis lancez sa `command` dans le
dossier du zip, en remplaçant `<slug>.zip` par le nom du fichier. L'adresse ne sert qu'une fois, dix minutes. La
réponse de curl est la carte ou le refus ; `creator_get_map_3d_import` relit le résultat et, pour un refus
`map_package_invalid`, chaque manque à corriger dans Blender avant de réexporter.
""", "en": """# 3D map building guide

For the AI of a universe creator who has Blender. You build the map in 3D in the creator's Blender, look at a control
render at each step, then export with the platform kit (`{kit_uri}`, version {kit_version}). The platform does no 3D
computation: it receives the exported package. Without Blender, maps stay 2D (generated images, imports, detected or
drawn walls): nothing changes.

## 1. Setup
- Blender 5.3 (the kit is verified with this version; older ones are not), or the Python module `bpy` 5.3.
- Cycles rendering, on the CPU if needed: no graphics card required.
- Download the kit (resource `{kit_uri}` or tool `creator_get_map_3d_kit`) and save it as `{kit_filename}` without
  changing it: it sets the camera and lighting so that every map looks alike.

## 2. Scale and grid
- 1 Blender unit = 1 metre.
- The size of a cell comes from the universe's rules module (`zones.default_cell_feet`, 5 feet in D&D 5e and in
  Starfinder 2e): pass it to the kit with `--distance` and `--unite` (`ft` or `m`). A 5-foot cell is 1.5 m wide
  (1 foot = 0.3 m, as in the rules engine).
- A W × H map spans from the origin (0, 0) to (W × cell, H × cell), towards +X (east) and +Y (north). The top-left
  corner of the image is north-west.
- Put walls on grid lines and doors from one grid node to another.

## 3. Naming objects
The kit only reads names. Any object without ":" in its name is fixed scenery, rendered on the base image. An unnamed
child follows its parent: a chest made of several parts goes under one named object. A named child (a `gm:` treasure
inside a chest) keeps its own role. An object with an unknown prefix is never rendered on the base image. "Under" means Blender parenting (Parent), not
a *Child Of* constraint. A `prop:` element under a `gm:` one (enemy with states) is GM-only.

| Name | Meaning | Custom properties |
|---|---|---|
| `wall:<id>` | wall: a straight box, the kit takes its long axis; height = top of the box | — |
| `window:<id>` | window: blocks movement, not sight | — |
| `door:<id>@closed`, `door:<id>@open` | door, one object per state; `@closed` gives the position | on `@closed`: `locked` (boolean), `dc` (1 to 40) |
| `door:<id>@wall` | secret door: its plain wall look, **same material as the wall next to it** | on `@closed`: `secret` = true, `dc` |
| `light:<id>` | game light (torch, brazier): computed live by the table, never rendered | `bright`, `dim` in cells (4 and 8 by default), `on` |
| `elev:<id>` | raised area (dais, roof): mesh with faces, **convex** (split an L-shaped area into several); altitude = top of the object | — |
| `difficult:<id>` | difficult terrain, **convex** like raised areas | — |
| `prop:<id>@<state>` | movable element (chest, boulder, destructible wall), one object per state | `state`: initial state |
| `gm:<id>` | trap, treasure, enemy: GM-only layer, never on the base image | — |

`<id>` and `<state>`: lower-case letters, digits and hyphens, at most 40 characters; `<id>` unique per list (walls,
windows and doors together). Watch out for Blender copies (`wall:a.001`, `door:d1@wall.001`): rename them, a badly named secret door would show
its passage.

## 4. Camera, lighting, ambiances
The kit adds its camera (top-down, orthographic, fitted to the grid), its sun and its sky, and turns the other lights
off for rendering: do not add lights to light the map. It renders one full image per ambiance: `jour` (day),
`crepuscule` (dusk), `nuit` (night), and `souterrain` (underground) when the place calls for it
(`--ambiances jour,crepuscule,nuit,souterrain`).

## 5. Map principles
- **Combat: readability before beauty.** A floor clearly distinct from the walls (light matte floor, dark wall tops),
  scenery aligned with the grid, no large object hiding cells for no reason, a point of interest that draws the eye
  (altar, fire, statue).
- **Region:** a landmark visible from afar, a river or a road that guides the eye, distant relief fading into the mist.

## 6. Secrets
- A secret door or hidden room has a `@wall` state **rendered as a plain wall**: that is what the base image shows.
  Its discovered version (`@closed`, `@open`) is a layer sent to players after discovery.
- Traps, treasure and enemies are `gm:` objects: never part of the fixed scenery.
- Only the door is hidden: the inside of a hidden room stays on the base image, the table's fog hides it from
  players.
- The scene file is only given to the GM and the creator.

## 7. Control render, at each step
```
blender -b scene.blend --python {kit_filename} -- --id map/<slug> --grille <W>x<H> --distance 5 --unite ft \\
    --sortie ./control --controle
```
`at` gives a position in cells, from the top-left corner of the image. Look at `controle.png`: the grid, walls (red), windows (blue), doors (green), secret doors (purple) and lights (yellow
crosses) are drawn over the scene, GM elements included. Also read the checks it prints, fix, start again.

## 8. Export
```
blender -b scene.blend --python {kit_filename} -- --id map/<slug> --nom-fr "<nom>" --nom-en "<name>" \\
    --grille <W>x<H> --distance 5 --unite ft --sortie ./<slug> --droits --zip
```
With the `bpy` module: `python {kit_filename} --blend scene.blend --id …` (same options).
`--droits`: the creator declares that the models and textures used are theirs or royalty-free; ask them.
Other options: `--px` (pixels per cell, 100 by default), `--echantillons` (samples, 32 by default), `--ambiances`. The `ambiances/` and `calques/` folders of the output belong to the kit: they are rebuilt at each
export.

Checks reported, without blocking the export:

| Code | Meaning |
|---|---|
| `mur_ouvert` | an end of a wall, door or window touches nothing (no other wall, no map edge) |
| `porte_non_alignee` | a door does not go from one grid node to another |
| `etat_manquant`, `etat_inconnu`, `etat_invalide` | door without `@closed` or `@open`, unknown or badly named state |
| `porte_secrete_sans_mur` | secret door without its `@wall` state: the base image would show the passage |
| `hors_carte` | element outside the grid (a wall entirely outside is removed) |
| `id_invalide`, `id_double`, `nom_inconnu` | name to fix (`door:d1` already means `door:d1@closed`) |
| `zone_non_convexe` | concave raised area or difficult terrain: removed, split it into convex areas |
| `lumiere_invalide`, `valeur_invalide`, `zone_invalide`, `aucun_mur`, `trop_d_elements` | property or data to fix (the element or value is removed) |
| `droits_non_declares`, `textures_non_emballees` | missing declaration or textures |
| `decoupe_hors_region` | the exported grid of a cut map goes beyond the region: link to the region removed |

## 9. Region and outdoor combat maps
- **A region scene** (relief, rivers, forests, roads, towns) gives the region map of the World map. Build it like a
  map, with a coarse grid (100 m cells for instance, `--unite m`), then export it with `--region`: one `jour` ambiance
  is enough, it needs no walls.
```
blender -b region.blend --python {kit_filename} -- --id map/<region> --nom-fr "<nom>" --nom-en "<name>" --region \
    --grille 40x30 --distance 100 --unite m --sortie ./<region> --droits --zip
```
- **An outdoor combat map** (glade, ford, pass) is cut out of the region scene, to keep the geography: open the
  `scene.blend` of the region package (the kit noted the region's extent in it), choose the south-west corner of the
  area in metres and the combat grid, then cut:
```
blender -b <region>/scene.blend --python {kit_filename} -- --decoupe --origine 1200,800 \
    --grille 20x16 --distance 5 --unite ft --sortie ./<place>.blend
```
  The kit removes the objects entirely outside the area, brings the area back to the origin and saves `<place>.blend`,
  without touching the region scene. Detail this new scene (trees, rocks, stream, walls), make your control renders,
  then export it as a combat map, **with the same grid**: the package carries where the map lies on the region map,
  which the platform checks. Send the region before its cut maps. The cut moves objects without a parent and what is
  parented to them (Parent): check an object held by a *Child Of* constraint or a hand-placed collection instance in
  the control render.
- **Interiors** (dungeons, buildings, caves) have their **own scenes**, never cut out of the region.
- Region map principles: see § 5.

## 10. The package
The `<slug>` folder (and `<slug>.zip`) holds `carte.json`, `ambiances/<ambiance>.webp`,
`calques/<ambiance>/<type>.<id>[.<state>].png`, `scene.blend` (textures packed) and `controle.png`. `carte.json` gives
the grid, walls, doors, windows, lights and heights in the platform's map model, where each layer goes, the sha256 of
each file and the checks.

To send it to the universe, never read the zip or pass it as base64: call `creator_import_map_3d` (options:
`expected_revision` to replace an existing map, `visibility`), then run its `command` in the zip's folder, replacing
`<slug>.zip` with the file name. The address works once, for ten minutes. curl's answer is the map or the refusal;
`creator_get_map_3d_import` reads the result again and, for a `map_package_invalid` refusal, each gap to fix in
Blender before exporting again.
"""}


def kit_source() -> str:
    return Path(kit_carte3d.__file__).read_text(encoding="utf-8")


def kit_info() -> dict[str, Any]:
    source = kit_source()
    return {"uri": KIT_URI, "filename": KIT_FILENAME, "version": kit_carte3d.KIT_VERSION,
            "sha256": hashlib.sha256(source.encode("utf-8")).hexdigest()}


def render(lang: str) -> str:
    return TEXT[lang].format(kit_uri=KIT_URI, kit_version=kit_carte3d.KIT_VERSION, kit_filename=KIT_FILENAME)


def read(uri: str) -> tuple[str, str] | None:
    """(texte, type MIME) d'une ressource du guide ou du kit ; None si l'URI n'en est pas une."""
    if uri == KIT_URI:
        return kit_source(), "text/x-python"
    lang = uri.removeprefix(GUIDE_URI + "/") if uri.startswith(GUIDE_URI + "/") else None
    return (render(lang), "text/markdown") if lang in LANGS else None
