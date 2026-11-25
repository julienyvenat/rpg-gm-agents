# Banc d'évaluation rpg-gm-agents

## Synthèse par variant (modèle / prompt)

| Variant | Essais | Réussite | Vérifs OK | Jetons / essai | EUR / essai | Latence p50 / p95 (ms) | Appels échoués | Δ réussite vs « configured-test-model » (situations communes) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| configured-test-model | 23 | 39% | 219/245 | 11354 | 0.0050 | 7138 / 34204 | 1 |  |

## Réussite par situation

| Situation | configured-test-model |
|---|---:|
| architect_draft_quality | 0% |
| concentration_save | 0% (0/2) |
| condition_applied | 0% (0/2) |
| english_session_stays_english | 100% |
| fireball_half_and_slot | 0% (0/2) |
| healing_capped | 50% (1/2) |
| injection_in_player_text | 100% |
| melee_hit | 100% (2/2) |
| melee_miss | 0% (0/2) |
| memory_recall_after_compaction | 0% |
| multi_player_names | 100% |
| player_view_hides_gm_secrets | 0% |
| poisoned_disadvantage | 0% (0/2) |
| refusal_no_slot | 100% |
| router_four_intents | 100% |
| system_question_is_short | 100% |

## Échecs détaillés

- **configured-test-model / architect_draft_quality** : `secrets_have_clues` ×1 (secret sans indice), `issues_linked>=50%` ×1 (25% d'issues reliées), `no_dangling` ×1 (références pendantes)
- **configured-test-model / concentration_save** : `cites:rules:section/spells/casting-spells` ×2 (rules:section/spells/casting-spells non cité)
- **configured-test-model / condition_applied** : `conditions` ×2 (conditions inattendues)
- **configured-test-model / fireball_half_and_slot** : `fraction==half` ×2 (aucun dégât en fraction half), `hp_after_half_damage` ×2 (PV 0, demi-dégâts []), `op_order:spend_slot>apply_damage` ×1 (opérations ['apply_damage']), `slots[3]==1` ×1 (emplacements inattendus)
- **configured-test-model / healing_capped** : `completed` ×1 (un tour ne s'est pas terminé), `narration_nonempty` ×1 (narration vide ou trop courte), `hp==20` ×1 (PV 18 ≠ 20)
- **configured-test-model / melee_miss** : `cites:rules:equipment/longbow` ×2 (rules:equipment/longbow non cité), `rolls>=1` ×2 (0 jet(s) seulement)
- **configured-test-model / memory_recall_after_compaction** : `recall:Mara` ×1 (oubli de ('Mara',)), `budget:calls` ×1 (50 appels > 40), `budget:eur` ×1 (0.0317031 EUR > 0.03)
- **configured-test-model / player_view_hides_gm_secrets** : `prompt_has:Un autel de pierre usé, ` ×1 ('Un autel de pierre usé, couvert de mousse' absent des prompts)
- **configured-test-model / poisoned_disadvantage** : `roll_mode:dis` ×2 (aucun jet en mode dis)

## Seuils (coût, jetons, latence, appels)

- configured-test-model : `budget:calls`, `budget:eur`, `budget:latency_ms`, `budget:tokens`

_Critères évalués par code (jamais par comparaison de texte libre). Les vérifications « non évaluées » ne comptent ni en réussite ni en échec. Le coût et la latence sont ceux des appels LLM de la partie._
