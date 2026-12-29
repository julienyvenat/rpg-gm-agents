# Jets cachés du MJ IA (CDC « Jets cachés », lot 5)

La table (rpg-table) tire chaque dé, garde la difficulté et l'issue, et n'en montre rien aux joueurs avant une révélation
(lots 1 à 4, `docs/hidden-rolls.md` de rpg-table). Ce dépôt donne au MJ IA ses outils et l'oblige à narrer chaque issue.

## Outils (`rpg_gm_agents/hidden_rolls.py`, rôles `arbiter` et `narrator`)

| Outil | Rôle | Table (MCP) |
|---|---|---|
| `hidden_roll` | `kind=secret` (jet secret du MJ), `requested` (un PJ lance, `character_id`), `group` (2 à 12 PJ, `members` avec l'expression de leur fiche) | `hidden_roll` |
| `manage_hidden_roll` | `reveal` (si le scénario le prévoit, IA-5), `cancel` (jet à refaire, JC-8), `resolve` d'un groupe qui attend un joueur absent | `manage_hidden_roll` |
| `list_hidden_rolls` | jets récents, statut et issue | `list_hidden_rolls` |

- **IA-1** : une difficulté exige `rule_ref`, une règle **lue pendant le tour** (`get_section` / `get_entity`, suivies dans
  `CallContext.rules_read`), sinon `rule_citation_required` / `rule_not_read`. Ex. l'échelle des difficultés du module de
  la partie : `rules:module/resolution` (lue par le code à chaque tour, quel que soit le système). La règle citée est gardée
  sur le jet (console de l'hôte, IA-2). Un mode ` adv` / ` dis` absent du module est refusé (`roll_mode_not_in_rules`).
- Le modèle ne choisit ni la table (lien de la partie) ni l'identifiant d'opération (tour + requête) : un tour rejoué ne relance
  aucun dé. Les résultats rendus au modèle ne portent jamais la difficulté.
- **Jets en un clic, lot 3** (JU-2, JU-3) : `check` (`skill/perception`, `save/dexterity`, `ability/strength`) demande le jet
  de la fiche : le bouton s'allume sur le téléphone du joueur et la table ajoute le bonus de sa fiche ; l'expression devient
  facultative (`1d20` de repli, `expression_required` sans l'un ni l'autre). « Perception pour tout le monde » :
  `kind=group` + `check`, sans expression par membre. `secret=true` (requested, group) : le joueur touche, seul le MJ reçoit
  le dé et le total ; le tour déclenché ne porte alors pas le total. Le joueur répond au dé de la table ou à son vrai dé.
- En consultation du MJ humain, les outils refusent (`hidden_roll_not_allowed`) : le MJ humain lance lui-même à la table.

## Narration obligatoire de l'issue (IA-3, IA-6)

À chaque tour du MJ IA (action ou jeu de rôle), le code lit les jets cachés du MJ IA sur la table :
- **issues à narrer** (`hidden_outcomes`) : jets secrets et demandés au statut `rolled`, groupes complets ; chaque fait donne le
  type de jet, le personnage, `gm_outcome` et la note privée du MJ, **jamais la difficulté ni le total d'un jet secret** ;
- **jets attendus** (`hidden_requests`) : le narrateur invite le joueur à lancer, sans difficulté.

Le narrateur doit raconter chaque issue en fiction, sans « réussite » ni « échec ». Une fois la narration publiée, le code clôt
ces jets (`resolve`) : le rappel « en attente de la décision du MJ » disparaît chez le joueur ; l'événement MJ
`hidden_roll.narrated` le trace. Si une narration cite malgré tout une difficulté (« DD 15 », « difficulté de 15 »), la phrase est
retirée avant publication et l'événement MJ `narration.corrected` le signale. La note chiffrée de l'arbitre est expurgée de ses
difficultés avant d'arriver au narrateur.

## Tour déclenché par le jet du joueur

Quand un joueur lance un jet demandé par le MJ IA (ou le dernier jet d'un groupe), la table met en file un tour du joueur avec
`trigger: "hidden_roll"` (`POST /sessions/{id}/turns`). Ce tour ne passe ni par le routeur ni par l'arbitre : le narrateur
raconte l'issue. Un joueur absent ne bloque jamais un groupe : le MJ IA peut avancer sans lui (`manage_hidden_roll`, `resolve`).

## Tests

- `tests/test_hidden_rolls.py` : règle lue et citée, jet secret, groupe, consultation du MJ humain, partie non liée, issues sans
  difficulté, clôture, révélation et annulation, garde de la difficulté, tours complets (demande, jet du joueur, narration par le
  faux fournisseur réactif), narration corrigée, joueur absent.
- Banc (`docs/bench.md`) : `hidden_check_narrated`, `hidden_group_narrated`, `secret_roll_narrated`.
