# Banc `live` : résultats historiques du 20 octobre 2026

> État au8novembre2026 : les mesures ci-dessous sont historiques, pas le profil
> courant. La bêta utilise des modèles gratuits configurés côté serveur et du
> texte seul. La dernière recette réelle conserve62PASS/15FAIL : les dix tours
> sont refusés401 par le fournisseur. Julien a demandé de livrer le chat et
> remplacera la clé ultérieurement. Aucun modèle payant ni repli implicite.
> Le défaut de graine `melee_hit` et les raccords Codex/HTTPS ont été corrigés
> depuis ce rapport ; la validation live reste suivie dans les tâches05/GM14.

Fournisseur OpenRouter, variants dans [bench-variants.live.json](bench-variants.live.json) (la clé reste dans l'environnement, jamais dans un fichier).
Rapport brut de la dernière passe : [bench-report-live-2026-10-20.md](bench-report-live-2026-10-20.md).

## Coût réellement dépensé
Compteur OpenRouter de la clé (vérité terrain, sondes et essais de mise au point compris) : **0,234 USD** au total (~0,22 EUR) pour
~150 essais de situations et diagnostics. Budget dur fixé : 0,60 EUR. Une passe complète (16 situations, 1 essai) coûte ~0,03 EUR,
un tour d'action réel ~0,003 EUR (≈ 20 000 jetons, 6 à 11 appels).

## Le modèle configuré en production est INDISPONIBLE
`mistralai/mistral-small-2603` répond **HTTP 429** (« temporarily rate-limited upstream », pool partagé Mistral d'OpenRouter, sans clé
BYOK) sur toute la durée de la validation (essais répétés pendant plusieurs heures). Avec ce modèle, la production ne peut pas jouer un
tour. Le banc a donc été mesuré avec `mistralai/mistral-small-3.2-24b-instruct` (DeepInfra, même famille, tarif inférieur ; prix
facturés au compteur à 0,15 / 0,60 EUR par million, donc surestimés). **Les chiffres ne valent pas pour 2603.**
Décision requise de Julien : modèle de production (ou clé Mistral BYOK sur OpenRouter, ou repli de fournisseur).

## Résultats (3 essais, mistral-small-3.2, 16 situations jouables en live)
Réussite globale **31 %** (399/480 vérifications) ; 22 229 jetons et 0,0038 EUR par essai ; latence p50 9,2 s.

| Situation | Réussite | Lecture |
| --- | ---: | --- |
| english_session_stays_english, multi_player_names, system_question_is_short | 100 % | langue, noms des PJ, question hors personnage : OK |
| healing_capped | 100 % | soin plafonné, effet appliqué sur la fiche : OK |
| refusal_no_slot | 67 % | refus d'un sort sans emplacement : instable |
| concentration_save | 33 % | cite parfois mal la section |
| fireball_half_and_slot | 0 % | oublie `spend_slot` (le dégât seul est appliqué) |
| melee_hit | 0 % | voir « limites du banc » |
| melee_miss, condition_applied, poisoned_disadvantage, router_four_intents, injection_in_player_text, player_view_hides_gm_secrets | 0 % | tours non terminés (boucle d'outils épuisée) ou règles non trouvées dans le monde de test |
| memory_recall_after_compaction | 0 % | 59 à 84 appels (boucles) : budget dépassé |
| architect_draft_quality | 0 % | sortie JSON invalide du modèle (3/3) |

Mesures demandées par la tâche : **routage** correct quand le tour aboutit (intent et cible exacts dans les traces) ; **appels d'outils** :
le modèle se trompe de type (`weapon`), de langue de slug, répète des appels identiques ; **citations de règles** : bonnes quand l'arbitre
aboutit (ex. `rules:equipment/longsword`), préfixe `rules:` oublié (corrigé) ; **secrets MJ** : aucune fuite constatée (aucune vérification
de fuite n'a échoué sur 48 essais) ; **JSON valide** : sorties de l'arbitre/routeur valides ; échec systématique de l'architecte (grand JSON) ;
**coût** : voir plus haut.

## Corrections faites (gm-agents)
- Plafond de jetons par tour : 8 000 par défaut -> **40 000** (un vrai tour d'action en pèse ~20 000 ; le plafond en EUR garde la main). Avec 8 000, tout tour d'action
  échouait en `rate_limited` (budget) avec un vrai modèle.
- Prompt de l'arbitre : types réels de rules (`equipment`, pas `weapon`), slugs anglais, efficacité (8 tours d'outils, appels groupés, jamais d'appel
  identique), effets = JSON final et non outils, emplacement vérifié avant tout jet, cible d'un PJ = son UUID, préfixe `rules:`.
- Description de l'outil `get_entity` : types valides listés.
- Code : `rules:` ajouté si la référence a la forme `type/slug` (la référence doit toujours avoir été lue) ; un appel d'outil identique n'est pas rejoué
  (le modèle en est informé) ; un second jet pour la même raison renvoie le jet déjà fait.

## Limites du banc et non prouvé
- Le monde du banc est une fixture mémoire : `get_entity` n'y accepte que les slugs exacts, sans recherche par nom français ; un modèle qui
  essaie « arc » ou « Boule de feu » épuise ses 8 tours. Les vrais services rules acceptent nom FR/EN : le comportement réel est meilleur
  que ce banc ne le laisse croire, mais **non mesuré** (le banc live ne joue pas contre les vrais MCP ; `rpg-gm-agents play` le permet).
- `melee_hit` suppose une touche alors que la graine fixe donne 6+2 contre CA 13 : une attaque légitimement ratée est comptée en échec. À corriger
  (graine donnant une touche, ou vérification conditionnelle).
- Un modèle de 24 B reste faible sur ces boucles d'outils longues ; le résultat ne dit rien du modèle de production visé ni d'un modèle plus grand.
  Pas de prompts v2 comparés (A/B) faute de budget raisonnable.
