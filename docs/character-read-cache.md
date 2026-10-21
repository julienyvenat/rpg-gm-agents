# Lecture des fiches personnage : dédoublonnage par tour

Constat e2e : `characters:get_character` appelé ~24 fois par tour (237 appels sur 10 tours). Deux causes, deux remèdes.

## 1. Gardes d'autorité d'un tour délégué (cause principale)

Chaque garde d'autorité d'un tour lié à une table (avant/après chaque appel LLM, chaque outil, chaque effet, chaque trame SSE)
relit le contexte hub, l'appartenance et la fiche du PJ. Le contexte et l'appartenance restent relus à CHAQUE garde (aucun cache :
une exclusion ou une réaffectation est vue immédiatement). La fiche, elle, peut n'être relue qu'au plus toutes les
`GM_AGENTS_AUTH_SHEET_TTL_S` secondes, par tour ou par consultation. **Défaut : `0` (désactivé)** : chaque garde relit la
fiche. Ce cache garde des champs d'AUTORITÉ (propriétaire, campagne, édition, univers, nom) ; il n'a pas été demandé comme
exigence de sécurité et rien ne prouve qu'il soit nécessaire en production : il reste une option de performance à activer
explicitement (valeur 1-5 s, max 60) après mesure, en acceptant le compromis ci-dessous.

* Seuls les champs d'autorité sont gardés (`id`, `owner_sub`, `campaign_ref`, `edition_id`, `universe_ref`, `name`), jamais l'état
  (PV, emplacements, conditions) : un effet ne peut donc pas rendre ce cache périmé.
* Compromis assumé : un transfert de propriété ou un changement de campagne fait côté characters (sans changement du roster hub)
  est vu après au plus le TTL au lieu de la garde suivante.

## 2. Lectures du moteur et de l'arbitre

`CallContext.read_cache` (un dict par tour ou par consultation) sert les `get_character` répétés du même tour (fiche lue pour le
prompt de l'arbitre puis redemandée par le modèle). Règles : une copie est servie, jamais l'objet du cache ; une mutation du PJ
(`apply_damage`, `heal`, `spend_slot`, `add_condition`) vide son entrée avant l'appel et après (même en échec ou en conflit de
version) ; une erreur n'est jamais mémorisée ; les effets relisent toujours la fiche à neuf avant de muter (`fresh=True`, pour
obtenir `expected_version`) ; aucun partage entre tours.

## Mesure (tests/test_character_read_cache.py)

Un tour d'action complet (fake LLM, effet de dégâts appliqué) dont chaque garde passe par `TableBridge.authorize` : 29 gardes,
**31 appels `get_character` sans cache, 3 avec** (1 lecture d'autorité, la fiche de l'arbitre, la relecture fraîche avant l'effet).
Les logs `tool.call` portent `cached=true` pour une lecture servie par le cache du tour.

## Correctif D6 : projection fraîche dédiée (2026-10-21)

Les gardes sans cache appellent maintenant `get_character_authority` : mêmes droits de lecture complète et contrôle membership courant côté characters, mais uniquement id/propriétaire/campagne/édition/univers/nom/version. La requête SQL ne charge ni JSON de jeu ni catalogue de combat. Aucun cache d’autorité n’est activé : les changements restent détectés à la garde suivante. `get_character` complet reste réservé aux lectures de jeu et aux relectures fraîches avant effets. Déployer characters avec ce nouvel outil avant gm-agents ; une ancienne version échoue fermée. Le TTL optionnel existant reste désactivé par défaut.
