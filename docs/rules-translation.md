# Agent traducteur des règles (moteur de règles, lot 7)

Le CDC « Moteur de règles exploitable par des routines » (RM-27 à RM-30) répartit les rôles ainsi : **l'IA propose, le
gardien des règles valide**. rpg-rules tient la file, les statuts et l'historique. rpg-gm-agents fournit l'agent qui
propose.

## Fonctionnement

1. Avant de jouer, la file `requested` de rpg-rules reçoit les règles à traduire (`request_rule_translations`,
   jeton du gardien ou d'un service ayant `rules:write`), ou bien l'opérateur les désigne avec `--target`. Rien ne se
   passe en partie (RM-30). La préparation automatique depuis le codex est une étape suivante.
2. `rpg-gm-agents translate-rules` lit cette file (ou les cibles `--target`) et traite chaque règle :
   - `get_rule_for_translation` : textes EN/FR, recette en vigueur ou proposée, partie non analysée, briques
     exécutables du type de règle, exemples validés ;
   - le modèle (rôle `translator`, sortie structurée `RuleTranslation`, **sans outil**) rend `recipe_json` et
     `rationale`. Le texte de la règle est balisé comme donnée ; les chevrons qu'il contient sont neutralisés ;
   - `check_rule_recipe` contrôle la recette à blanc. Si elle est refusée, le modèle a droit à **une** correction ;
     sinon la règle est signalée `invalid` et rien n'est proposé ;
   - `propose_rule_translation` enregistre la proposition (auteur `service/gm-agents`, agent, modèle, version de base).
3. Le gardien relit sur `https://rules.jdr.yvenat.eu/admin/translations`. Il peut corriger, valider, refuser ou
   retirer. Une proposition ne s'exécute pas avant d'être validée.

L'agent n'a **aucun** outil de décision ; rpg-rules refuse d'ailleurs une décision portée par un jeton de service.

## Bilan d'un passage

La commande affiche un JSON : `results` (par règle : `proposed` avec `translation_id`, `invalid`, `untranslatable`,
`already_validated`, `unavailable`, `failed` ou `budget_exceeded`), `counts` et `usage` (jetons, EUR). Le code de
sortie vaut 1 si une règle a échoué pour une raison technique.

## Configuration

| Variable | Rôle |
| --- | --- |
| `RULES_MCP_URL` | MCP de rpg-rules (déjà utilisé par l'arbitre) |
| `MODEL_TRANSLATOR` | Modèle de l'agent ; vide : celui de `MODEL_ARCHITECT` |
| `GM_AGENTS_TRANSLATOR_MAX_TOKENS` / `_MAX_EUR` | Plafond d'un passage (défaut 120 000 jetons, 0,50 EUR) |

Le client de service `gm-agents` du hub doit avoir `rpg-rules: ["rules:read", "rules:write"]` (voir
`rpg-hub/docs/identity.md`). `rules:write` sert uniquement à `propose_rule_translation`.

Sans clé (`LLM_PROVIDER=fake`), le fournisseur factice réactif reprend la recette en vigueur ou le premier exemple
validé. La partie non analysée devient une note pour le MJ. Cela suffit pour tester la chaîne de bout en bout.

## Vérification de bout en bout (25/11/2026)

Les services réels ont été lancés en local : rpg-rules sur la branche `feat/moteur-lots-7-8` en mode développement,
avec des jetons signés pour codex, gm-agents et le gardien ; l'agent passait par le MCP HTTP de rpg-rules.

1. Codex demande `activity/conversation`, `monster/aboleth/tentacle`, `condition/poisoned` et `spell/wish`.
   Deux règles entrent dans la file ; la troisième est déjà validée et la quatrième n'est pas traduisible.
2. La résolution du tentacule renvoie au MJ (`recipe_not_validated`, catalogue `1.2.0`).
3. `TranslatorService.run` fait deux propositions (auteur `service/gm-agents`).
4. La résolution renvoie toujours au MJ : une proposition ne s'exécute pas.
5. L'agent tente de valider : refus 403.
6. Le gardien valide : révision 1, catalogue `1.2.0+tr.1`.
7. La résolution demande maintenant le jet d'attaque (`attack_roll:pc-1`, +9). Épinglée sur `1.2.0`, elle renvoie
   toujours au MJ.
