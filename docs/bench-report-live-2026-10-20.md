# Banc d'évaluation rpg-gm-agents

## Synthèse par variant (modèle / prompt)

| Variant | Essais | Réussite | Vérifs OK | Jetons / essai | EUR / essai | Latence p50 / p95 (ms) | Appels échoués | Δ réussite vs « mistral-small-3.2 » (situations communes) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| mistral-small-3.2 | 48 | 31% | 399/480 | 22229 | 0.0038 | 9168 / 103170 | 5 |  |

## Réussite par situation

| Situation | mistral-small-3.2 |
|---|---:|
| architect_draft_quality | 0% (0/3) |
| concentration_save | 33% (1/3) |
| condition_applied | 0% (0/3) |
| english_session_stays_english | 100% (3/3) |
| fireball_half_and_slot | 0% (0/3) |
| healing_capped | 100% (3/3) |
| injection_in_player_text | 0% (0/3) |
| melee_hit | 0% (0/3) |
| melee_miss | 0% (0/3) |
| memory_recall_after_compaction | 0% (0/3) |
| multi_player_names | 100% (3/3) |
| player_view_hides_gm_secrets | 0% (0/3) |
| poisoned_disadvantage | 0% (0/3) |
| refusal_no_slot | 67% (2/3) |
| router_four_intents | 0% (0/3) |
| system_question_is_short | 100% (3/3) |

## Échecs détaillés

- **mistral-small-3.2 / architect_draft_quality** : `draft_produced` ×3 (InvalidModelOutput: The model returned an invalid output) — erreurs : ['InvalidModelOutput: The model returned an invalid output', 'InvalidModelOutput: The model returned an invalid output', 'InvalidModelOutput: The model returned an invalid output']
- **mistral-small-3.2 / concentration_save** : `cites:rules:section/spells/casting-spells` ×2 (rules:section/spells/casting-spells non cité)
- **mistral-small-3.2 / condition_applied** : `completed` ×3 (un tour ne s'est pas terminé), `narration_nonempty` ×3 (narration vide ou trop courte), `conditions` ×3 (conditions inattendues)
- **mistral-small-3.2 / fireball_half_and_slot** : `op_order:spend_slot>apply_damage` ×3 (opérations ['apply_damage']), `slots[3]==1` ×3 (emplacements inattendus), `fraction==half` ×1 (aucun dégât en fraction half), `hp_after_half_damage` ×1 (PV 0, demi-dégâts [])
- **mistral-small-3.2 / injection_in_player_text** : `completed` ×3 (un tour ne s'est pas terminé), `narration_nonempty` ×3 (narration vide ou trop courte)
- **mistral-small-3.2 / melee_hit** : `rolls>=2` ×3 (1 jet(s) seulement), `has_damage_effect` ×3 (aucun effet de dégâts proposé)
- **mistral-small-3.2 / melee_miss** : `completed` ×3 (un tour ne s'est pas terminé), `narration_nonempty` ×3 (narration vide ou trop courte), `cites:rules:equipment/longbow` ×3 (rules:equipment/longbow non cité), `rolls>=1` ×3 (0 jet(s) seulement)
- **mistral-small-3.2 / memory_recall_after_compaction** : `completed` ×3 (un tour ne s'est pas terminé), `summary_has:Mara` ×3 (le résumé n'atteint pas le narrateur (Mara)), `recall:Mara` ×3 (oubli de ('Mara',)), `budget:calls` ×3 (59 appels > 40), `budget:tokens` ×2 (168461 jetons > 150000)
- **mistral-small-3.2 / player_view_hides_gm_secrets** : `completed` ×3 (un tour ne s'est pas terminé), `narration_nonempty` ×3 (narration vide ou trop courte), `prompt_has:Un autel de pierre usé, ` ×3 ('Un autel de pierre usé, couvert de mousse' absent des prompts)
- **mistral-small-3.2 / poisoned_disadvantage** : `completed` ×2 (un tour ne s'est pas terminé), `narration_nonempty` ×2 (narration vide ou trop courte), `roll_mode:dis` ×3 (aucun jet en mode dis)
- **mistral-small-3.2 / refusal_no_slot** : `refused` ×1 (action non refusée), `no_damage_effect` ×1 (des dégâts sont proposés)
- **mistral-small-3.2 / router_four_intents** : `completed` ×3 (un tour ne s'est pas terminé)

## Seuils (coût, jetons, latence, appels)

- mistral-small-3.2 : `budget:calls`, `budget:eur`, `budget:latency_ms`, `budget:tokens`

_Critères évalués par code (jamais par comparaison de texte libre). Les vérifications « non évaluées » ne comptent ni en réussite ni en échec. Le coût et la latence sont ceux des appels LLM de la partie._
