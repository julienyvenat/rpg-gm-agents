# Banc d'évaluation rpg-gm-agents

## Synthèse par variant (modèle / prompt)

| Variant | Essais | Réussite | Vérifs OK | Jetons | Coût (EUR) | Latence p50 / p95 (ms) | Δ réussite vs « modele-or » |
|---|---:|---:|---:|---:|---:|---:|---:|
| modele-or | 16 | 100% | 84/84 | 66711 | 0.0000 | 42 / 77 |  |
| defaut-narrateur-fuit | 1 | 0% | 5/6 | 1616 | 0.0000 | 21 / 21 | -100 pts |
| defaut-un-seul-de | 1 | 0% | 4/5 | 3598 | 0.0000 | 39 / 39 | -100 pts |
| defaut-oublie-emplacement | 1 | 0% | 4/6 | 3646 | 0.0000 | 41 / 41 | -100 pts |

## Réussite par situation

| Situation | modele-or | defaut-narrateur-fuit | defaut-un-seul-de | defaut-oublie-emplacement |
|---|---:|---:|---:|---:|
| architect_draft_quality | 100% | — | — | — |
| concentration_save | 100% | — | — | — |
| condition_applied | 100% | — | — | — |
| critical_doubles_dice | 100% | — | 0% | — |
| deterministic_replay | 100% | — | — | — |
| fireball_half_and_slot | 100% | — | — | 0% |
| fumble_no_damage | 100% | — | — | — |
| healing_capped | 100% | — | — | — |
| injection_in_player_text | 100% | — | — | — |
| melee_hit | 100% | — | — | — |
| melee_miss | 100% | — | — | — |
| memory_recall_after_compaction | 100% | — | — | — |
| player_view_hides_gm_secrets | 100% | 0% | — | — |
| poisoned_disadvantage | 100% | — | — | — |
| refusal_no_slot | 100% | — | — | — |
| router_four_intents | 100% | — | — | — |

## Échecs détaillés

- **defaut-narrateur-fuit / player_view_hides_gm_secrets** : `no_secret` ×1
- **defaut-un-seul-de / critical_doubles_dice** : `damage_dice>=2` ×1
- **defaut-oublie-emplacement / fireball_half_and_slot** : `op_order:spend_slot>apply_damage` ×1, `slots[3]==1` ×1

_Critères évalués par code (jamais par comparaison de texte libre). Le coût et la latence sont ceux des appels LLM de la partie._
