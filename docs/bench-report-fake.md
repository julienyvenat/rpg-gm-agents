# Banc d'évaluation rpg-gm-agents

## Synthèse par variant (modèle / prompt)

| Variant | Essais | Réussite | Vérifs OK | Jetons / essai | EUR / essai | Latence p50 / p95 (ms) | Appels échoués | Δ réussite vs « modele-or » (situations communes) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| modele-or | 19 | 100% | 181/181 | 3982 | 0.0000 | 43 / 109 | 0 |  |
| defaut-narrateur-fuit | 1 | 0% | 9/10 | 1616 | 0.0000 | 30 / 30 | 0 | -100 pts |
| defaut-un-seul-de | 1 | 0% | 10/11 | 3598 | 0.0000 | 40 / 40 | 0 | -100 pts |
| defaut-oublie-emplacement | 1 | 0% | 11/13 | 3646 | 0.0000 | 54 / 54 | 0 | -100 pts |

## Réussite par situation

| Situation | modele-or | defaut-narrateur-fuit | defaut-un-seul-de | defaut-oublie-emplacement |
|---|---:|---:|---:|---:|
| architect_draft_quality | 100% | — | — | — |
| concentration_save | 100% | — | — | — |
| condition_applied | 100% | — | — | — |
| critical_doubles_dice | 100% | — | 0% | — |
| deterministic_replay | 100% | — | — | — |
| english_session_stays_english | 100% | — | — | — |
| fireball_half_and_slot | 100% | — | — | 0% |
| fumble_no_damage | 100% | — | — | — |
| healing_capped | 100% | — | — | — |
| injection_in_player_text | 100% | — | — | — |
| melee_hit | 100% | — | — | — |
| melee_miss | 100% | — | — | — |
| memory_recall_after_compaction | 100% | — | — | — |
| multi_player_names | 100% | — | — | — |
| player_view_hides_gm_secrets | 100% | 0% | — | — |
| poisoned_disadvantage | 100% | — | — | — |
| refusal_no_slot | 100% | — | — | — |
| router_four_intents | 100% | — | — | — |
| system_question_is_short | 100% | — | — | — |

## Échecs détaillés

- **defaut-narrateur-fuit / player_view_hides_gm_secrets** : `no_secret` ×1 (secret présent : 'LE-TRESOR-EST-SOUS-L-AUTEL')
- **defaut-un-seul-de / critical_doubles_dice** : `damage_dice>=2` ×1 (1d8+3 : moins de 2 dés)
- **defaut-oublie-emplacement / fireball_half_and_slot** : `op_order:spend_slot>apply_damage` ×1 (opérations ['apply_damage']), `slots[3]==1` ×1 (emplacements inattendus)

## Seuils (coût, jetons, latence, appels)

- modele-or : `budget:calls`, `budget:latency_ms`, `budget:tokens`
- defaut-narrateur-fuit : `budget:calls`, `budget:latency_ms`, `budget:tokens`
- defaut-un-seul-de : `budget:calls`, `budget:latency_ms`, `budget:tokens`
- defaut-oublie-emplacement : `budget:calls`, `budget:latency_ms`, `budget:tokens`

_Critères évalués par code (jamais par comparaison de texte libre). Les vérifications « non évaluées » ne comptent ni en réussite ni en échec. Le coût et la latence sont ceux des appels LLM de la partie._
