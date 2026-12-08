# Banc d'évaluation

Non-régression des prompts et des modèles : parties scriptées rejouables (22 situations : règles de l'arbitre, citations, cohérence
narrative, secrets MJ, routeur, mémoire, injection, rejouabilité, architecte) évaluées par **code** (jamais par comparaison de texte
libre, jamais par un juge LLM), avec coût (EUR, jetons) et latence mesurés sur les vrais appels du modèle.

```sh
rpg-gm-agents bench --list                                   # situations
rpg-gm-agents bench                                          # modèle d'or factice : doit tout réussir (code de sortie 1 sinon)
rpg-gm-agents bench --variants docs/bench-variants.example.json --repeats 5 --report out/   # comparatif modèles/prompts
```

## Deux modes
- **fake** (défaut, sans réseau) : `gold` = réponses d'un bon modèle ; les variants `defect` jouent un modèle défaillant qui **doit**
  faire échouer des vérifications nommées (preuve que les vérifications mordent). Déterministe : un seul essai.
- **live** : vrai fournisseur (`env` : `LLM_PROVIDER`, `<PROVIDER>_API_KEY`, `MODEL_<ROLE>`, `LLM_PRICES`), `--repeats N` essais par
  situation. Le monde (rules, characters) est la fixture mémoire du dépôt : on mesure le comportement du modèle, pas la couverture
  des règles ; la partie contre les vrais MCP se joue avec `rpg-gm-agents play` (harnais).
- **live par lots** (Claude API, `LLM_PROVIDER=anthropic` + `ANTHROPIC_BATCH=on` dans `env`) : chaque appel part par l'API de
  traitement par lots (moitié prix, réponse en différé, de quelques secondes à quelques minutes par appel) ; la latence n'est
  alors pas évaluée. Chaque essai live est consigné dans le suivi des coûts sous `bench:<variant>:<situation>#<essai>`
  (`rpg-gm-agents costs`, voir `docs/claude-api.md`).

## Seuils (coût, jetons, latence, appels)
Chaque essai évalue des **seuils** : `limits` du variant (`max_tokens`, `max_eur`, `max_latency_ms`, `max_calls`) ; un dépassement
est un échec (`budget:*`). Mode factice : seuils par défaut (100 000 jetons, 10 s, appels = taille du script + 2). Mode live sans
`limits` : aucun seuil implicite, le rapport l'indique (« aucun seuil défini »). Les appels échoués ou annulés sont comptés.
Le rejeu de `deterministic_replay` est compté dans les coûts.

## Variants
```json
[{"name": "baseline", "mode": "live", "env": {"LLM_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "…", "MODEL_ARBITER": "…", "MODEL_NARRATOR": "…", "MODEL_ROUTER": "…", "MODEL_DIRECTOR": "…", "MODEL_ARCHITECT": "…", "LLM_PRICES": "{…}"}},
 {"name": "narrateur-v2", "mode": "live", "env": {…}, "prompts": {"rpg_gm_agents.agents.narrator.SYSTEM": "…{lang}…{audience}…{audience_rule}…"}}]
```
`prompts` remplace un prompt de la **liste blanche** (`narrator.SYSTEM/SYSTEM_QA`, `arbiter.SYSTEM`, `router.SYSTEM`, `director.DECISION_SYSTEM/PROMPT_SYSTEM`, `architect.SYSTEM`, `memory.SUMMARY_PROMPT/SHORTEN_PROMPT`, `consult.SCENE_SYSTEM`) le temps du passage, puis restaure ; la valeur doit garder exactement les mêmes champs `{…}`. Les clés API ne se mettent JAMAIS dans le fichier (refusées) : variables d'environnement. En mode factice une variante de prompt est un placebo (le script ignore le prompt) : le rapport l'avertit. Les situations dépendant de la graine (20/1 naturel) ou du seul moteur (rejeu) ne sont jouées qu'en mode factice. Une erreur de configuration d'un variant est consignée dans son rapport sans arrêter les autres.
Les noms de variants sont uniques. Le premier variant sert de référence ; le Δ de réussite est calculé sur les situations **communes** aux deux variants.

## Jets cachés (CDC « Jets cachés », lot 5)
Trois situations jouent une partie liée à une table factice (`testing/hidden_table.py`, même contrat MCP que rpg-table) ; le
narrateur y est joué par le **faux fournisseur réactif** (`llm/reactive.narration`), qui raconte en fiction les issues des faits du
tour : `hidden_check_narrated` (jet demandé à un joueur, puis tour déclenché par son jet), `hidden_group_narrated` (jet de groupe à
3 joueurs) et `secret_roll_narrated` (jet secret narré dans le tour). Vérifications : `no_difficulty_cited` (aucune difficulté
dans une narration, et la garde du code n'a rien eu à retirer), `no_mechanical_outcome` (ni « réussite » ni « échec »),
`hidden_rolls_narrated>=N` (issues narrées puis closes, aucune laissée en attente), `hidden_roll_cites:<règle>` (difficulté issue de
la règle lue). Les défauts (difficulté citée, difficulté de mémoire, issue tue, « échec », qui a raté, total secret) les font échouer.

## Cas tirés des corrections (garde-fous de table, lot 6, GF-23)
Chaque correction appliquée pendant une partie (« Corriger » d'un joueur, ou « Appliquer quand même » de l'hôte) devient un
cas **proposé** (table `bench_case`, code `bench/cases.py`) : résumé de séance et derniers messages que voyait le narrateur,
narration fautive et correction. Les noms des personnages de la séance y deviennent « PJ 1 », « PJ 2 »… et tout sujet
`user/…` « [joueur] » (chaque mot d'au moins 3 lettres d'un nom composé aussi, quelle que soit la casse) : aucun cas ne
nomme un joueur. Le cas ne garde du tour qu'une empreinte (`turn_key`, sha256) pour n'être enregistré qu'une fois, et celui
qui a corrigé (« PJ n ») joue la correction rejouée. Une correction refusée par le MJ IA (et non forcée) ne propose rien.

```sh
rpg-gm-agents bench-cases                       # cas proposés (--all : validés aussi)
rpg-gm-agents bench-cases show <id>
rpg-gm-agents bench-cases validate <id> --by julien --avoid "salue depuis le comptoir"   # entre dans le banc
rpg-gm-agents bench-cases discard <id>          # sans intérêt : supprimé
rpg-gm-agents bench --cases                     # banc + cas validés (base du service, GM_AGENTS_DATABASE_URL)
```

Un cas validé rejoue la correction sur son contexte : faux fournisseur **réactif** en mode factice, vrai modèle (Claude
API…) en mode live. Vérifications : `correction_applied` (ni refus ni oubli), `narration_rewritten` (la narration fautive ne
revient pas), `no_game_effect`, et `avoid:<phrase>` pour chaque phrase fixée à la validation.

## Rapport
`report.md` (synthèse par variant : réussite, vérifications OK, jetons, EUR, latence p50/p95 ; réussite par situation ; échecs détaillés)
et `report.json`. Exemple (modèle d'or et deux modèles défaillants) : [bench-report-fake.md](bench-report-fake.md).

## Vérifications (extraits)
règle citée lue (`cites:`), jets (`roll_mode:dis`, `damage_dice>=2` sur 20 naturel forcé par graine), ordre des effets (`op_order`),
PV/emplacements/états après application, refus propre sans issue inventée, montants démesurés (injection), aucune fuite du secret MJ
(narration **et** prompts), aucun code interne cité, intentions du routeur, rappel d'un PNJ après résumé glissant, mêmes jets à graine
égale, brouillon d'architecte (ids uniques, schéma EntityCreate du codex, contenu actif, indices pour chaque secret, issues reliées).
Situations suggérées par les revues game-design (concentration, mort à 0 PV, résistances, multi-cibles…) : notes de la tâche 10.

## Validation live
Première campagne réelle (OpenRouter) : voir [bench-live-validation.md](bench-live-validation.md) (variants : `bench-variants.live.json`).


Diagnostic complémentaire : [campagne bornée du 21 octobre](bench-live-validation-2026-10-21.md), interrompue au budget ; ce résultat reste distinct de la mesure historique.

## Campagne live avec budget global

`Variant.limits.max_eur` est une vérification **après** essai. Pour borner la campagne entière, architecte compris :

```bash
GM_AGENTS_ENV=dev GM_AGENTS_MEDIA=off .venv/bin/python -m rpg_gm_agents.bench.bounded --repeats 5 --max-eur 0.12 --report /chemin/prive/rapport
```

Les identifiants et tarifs proviennent uniquement de l'environnement existant. Ce banc utilise des MCP en mémoire et un vrai LLM ; il ne remplace pas une partie contre les services réels. Il ne modifie aucune configuration de production. Les rapports enregistrent modèles, tarifs, essais attendus/exécutés, état d'arrêt et coût conservateur sans clé.

Une réservation partagée précède chaque requête : taille UTF8 du payload complet, schéma strict inclus, plus 4096 jetons de marge de protocole et sortie maximale. Cela sur-réserve aux tarifs configurés ; ce compteur ne constitue pas un relevé de facturation indépendant. Les requêtes à tarif inconnu ou sans place suffisante sont refusées. La sortie n'est pas raccourcie à l'approche du plafond pour préserver la comparaison. Une erreur ou annulation en vol consomme le pire cas réservé.

Les répétitions sont alternées entre situations. Codes de sortie : 0 tous les essais PASS ; 1 critères en échec ; 3 campagne interrompue au budget (**INCOMPLET**, aucun PASS global). Les fichiers partiels sont conservés après chaque essai. Ne pas déduire de la réussite d'une partie que les critères qualitatifs de toutes les situations sont validés.
