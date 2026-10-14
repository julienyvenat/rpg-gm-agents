# Banc d'évaluation

Non-régression des prompts et des modèles : parties scriptées rejouables (16 situations : règles de l'arbitre, citations, cohérence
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

## Variants
```json
[{"name": "baseline", "mode": "live", "env": {"LLM_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "…", "MODEL_ARBITER": "…", "MODEL_NARRATOR": "…", "MODEL_ROUTER": "…", "MODEL_DIRECTOR": "…", "MODEL_ARCHITECT": "…", "LLM_PRICES": "{…}"}},
 {"name": "narrateur-v2", "mode": "live", "env": {…}, "prompts": {"rpg_gm_agents.agents.narrator.SYSTEM": "…{lang}…{audience}…{audience_rule}…"}}]
```
`prompts` remplace des constantes de module (`rpg_gm_agents.<module>.<CONSTANTE>`, majuscules) le temps du passage, puis restaure.
Le premier variant sert de référence au rapport (colonne « Δ réussite »).

## Rapport
`report.md` (synthèse par variant : réussite, vérifications OK, jetons, EUR, latence p50/p95 ; réussite par situation ; échecs détaillés)
et `report.json`. Exemple (modèle d'or et deux modèles défaillants) : [bench-report-fake.md](bench-report-fake.md).

## Vérifications (extraits)
règle citée lue (`cites:`), jets (`roll_mode:dis`, `damage_dice>=2` sur 20 naturel forcé par graine), ordre des effets (`op_order`),
PV/emplacements/états après application, refus propre sans issue inventée, montants démesurés (injection), aucune fuite du secret MJ
(narration **et** prompts), aucun code interne cité, intentions du routeur, rappel d'un PNJ après résumé glissant, mêmes jets à graine
égale, brouillon d'architecte (ids uniques, schéma EntityCreate du codex, contenu actif, indices pour chaque secret, issues reliées).
Situations suggérées par les revues game-design (concentration, mort à 0 PV, résistances, multi-cibles…) : notes de la tâche 10.
