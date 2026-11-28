# Agent de préparation du scénario (lot 1)

CDC « Préparation du scénario en amont » v1.0, lot 1 (PS-1 à PS-3, PS-7). Code : `rpg_gm_agents/agents/preparer.py`
(plan, empreintes, prompt) et `rpg_gm_agents/preparation_service.py` (passage sur la file). Tests :
`tests/test_preparer.py`, avec le faux fournisseur réactif et un faux codex au contrat du lot 0 de rpg-codex
(`docs/preparation.md` du codex).

## Déclenchement

Le codex met en file, sans action du créateur, toute scène enregistrée au Studio, les scènes d'un PNJ ou d'un lieu
modifié, et le stock d'un univers créé ou modifié. `rpg-gm-agents prepare --watch` vide cette file en continu
(pause `--interval`, 30 s par défaut, quand elle est vide) : c'est la préparation automatique. Sans `--watch`, un seul
passage ; `--scene universe/x:scene/y` prépare une scène précise. Jamais pendant un tour de jeu.

## Ce qui est préparé

| Rattachement | Éléments (clé) |
| --- | --- |
| Scène | `narration` (`main`), `image` (`main`, prompt anglais), `music` (`main` : humeur + requête de banque de sons), `npc_line` (`<pnj>#1`, `<pnj>#2` par PNJ présent), `waiting_text` (`1` à `3`) |
| Univers | `waiting_text` (`1` à `8`), stock de secours (PS-7) |

Narration, répliques et textes d'attente sont `ready`. Image et musique restent `in_progress` : le fichier viendra de
rpg-media (lot 2 : génération, banques de sons).

## Repréparation partielle (PS-3) et corrections (PS-6)

Chaque partie (narration, image, musique, répliques d'un PNJ, textes d'attente) a une empreinte SHA-256 de ses seules
entrées : champs lus de la scène, du lieu, du PNJ, de l'acte, du scénario et de l'univers, langue et version de la
consigne. Les champs envoyés au modèle et ceux des empreintes viennent de la même liste (`FIELDS`). Seules les parties
dont l'empreinte a changé, qui manquent ou qui sont en erreur sont redemandées, en un appel au modèle par scène.
Modifier un PNJ ne reprépare que ses répliques ; modifier le lieu ne touche pas aux répliques.

Un élément corrigé à la main est exclu **avant** l'appel au modèle : il n'est même pas demandé. Le codex refuse de
toute façon de l'écrire ou de le retirer. Un PNJ retiré de la scène : ses répliques non corrigées sont retirées.

Les dénouements d'une scène (`issues`) ne sont jamais envoyés au modèle. Le matériau est balisé comme donnée (`<` et
`>` neutralisés) : une consigne cachée dans un texte du Studio n'est pas suivie.

## Échecs et budget

- Le modèle échoue : les parties touchées passent `error` (`generation_failed`, en gardant leur dernier contenu, donc
  « à revoir » dans le Studio). La demande reste en file et sera retentée au prochain passage.
- Une sortie manquante pour un élément : `error` / `missing_output`.
- Plafond par passage : `GM_AGENTS_PREPARER_MAX_TOKENS` (200 000) et `GM_AGENTS_PREPARER_MAX_EUR` (1,00). Au-delà,
  le passage s'arrête et les scènes restantes attendent le suivant (`budget_exceeded`).

## Droits

Outils `get_preparation_queue`, `get_preparation_material` et `store_prepared_elements` du codex, avec le scope de
service `codex:prepare` (jamais exposé à un modèle, rôle `engine` seulement). Le hub doit l'accorder au compte de
service de rpg-gm-agents : ajouter `"codex:prepare"` à ses grants `rpg-codex`.
