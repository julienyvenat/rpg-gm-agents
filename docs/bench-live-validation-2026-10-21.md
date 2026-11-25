# Diagnostic live borné — 21 octobre 2026

## Verdict : INCOMPLET, pas de validation qualitative globale

Commande exécutée uniquement dans le conteneur gm-agents de **rpgplat-test**, révision `7f5c9a1` :

```bash
python -m rpg_gm_agents.bench.bounded --repeats 5 --max-eur 0.12 --report /tmp/rpg-bench-20261021
```

OpenRouter, modèle de test existant `openai/gpt-4.1-mini` pour les cinq rôles, prix configurés 0,37/1,48 EUR par million entrée/sortie. Aucun choix ni modification de production. Les MCP du banc sont des fixtures mémoire ; seuls les appels LLM sont réels.

Le processus est sorti avec le code **3**, après **23/80 essais**, réservation globale arrêtée avant l'appel suivant : **0,11486354 EUR**, 261143 jetons comptés. L'essai final de soin est interrompu au budget et ne mesure pas sa qualité. Ces montants sont calculés aux tarifs configurés, sans relevé de facture indépendant. Pas de requête supplémentaire pour terminer artificiellement le banc.

[Rapport brut](bench-report-live-2026-10-21.md) :9/23 essais entièrement PASS (39,1%),219/245contrôles. Ce ratio comprend des attentes invalides de fixtures et un essai interrompu : **ce n'est pas un taux de justesse SRD du modèle**. Il ne prouve pas cinq répétitions par situation.

## Diagnostic indépendant des attentes

| Situation | Interprétation des échecs |
| --- | --- |
| Fireball moitié | Ancienne graine : sauvegarde 7 contre DD15 ; les dégâts entiers sont légitimes. Le gold exigeait à tort moitié. Un essai oublie aussi le slot, à réévaluer séparément avec une fixture correcte. |
| Vue joueur codex | Fixture public uniquement avec jeton TP ; le contrat courant utilise jeton service T + `view=player`. Le secret reste filtré, mais le texte public attendu manque. |
| Mémoire | La question/gold supposent une épée forgée par Mara alors que seule une rencontre est établie. Le director média hérité augmente aussi les appels : 50 et 0,0317 EUR pour cet essai. |
| Arc et désavantage poison | Inventaire/arme non établis : un refus faute de données peut être légitime. Ne pas convertir ces échecs en oubli de règle du modèle. |
| État infligé | Le joueur affirme qu'un piège l'empoisonne sans état serveur ; l'application automatique n'est pas une attente sûre. |
| Concentration | Concentration et dégâts non établis ; section exacte exigée non découvrable avec la recherche minimale de la fixture. |
| Architecte | Brouillon produit mais contrôles indices, 50% d’issues reliées et références résolues en échec. Conserver ces findings : le draft brut n'est pas archivé par ce runner, donc diagnostic limité aux contrôles enregistrés. Le contrôle externe du schéma Codex est non évalué dans le conteneur (None), faute de sources Codex voisines. |

Le banc a hérité du mode médias `images+speech` du test. Une variable d'override initiale mal nommée n'a pas désactivé ce mode ; tous ces jobs étaient des fixtures, et leurs appels LLM de direction sont compris dans la réservation globale. Le prochain banc force explicitement `GM_AGENTS_MEDIA=off` au niveau du variant pour isoler les autres capacités.

## Correctifs après cette mesure, sans rejeu payant

- Sauvegarde Fireball : graine fixe assurant une sauvegarde réussie avec les caractéristiques de la fixture, dans les deux ordres usuels de jets ; contrôles slot/dégâts inchangés.
- Lore : fixture accepte le contrat `view=player` et le jeton joueur historique ; tests des deux chemins avec recherche du texte public et absence du secret.
- Mémoire : question et résumé portent uniquement sur la rencontre connue, aucune forge inventée.
- Médias désactivés dans le variant du banc, valeur enregistrée dans ses futurs rapports.
- Soins : fixture et scripts gold corrigés à 2d8+modificateur, conformément au SRD 5.2.1 local (`rpg-rules/data/dnd5e/srd-5.2.1/entities/spell.json`, `spell/cure-wounds`).

92 tests ciblés (banc, budget et arbitre) PASS, revue indépendante PASS. La suite hors services réels avait 479 PASS et 9 SKIP en 73,16 s juste avant l’ultime correction Soins. Ces corrections ne réécrivent pas les résultats bruts et n'ont pas été remesurées avec un LLM. Les contrôles de qualité de l'architecte restent exigés.

Avant une nouvelle mesure : expliciter les préconditions d’armes/concentration/piège. Le choix du modèle et la campagne de cinq répétitions restent ouverts dans la tâche14.

## Conservation des preuves

Répertoire hors Git : `/home/julieny/rpg-platform-test/e2e/results/bench-20261021-bounded/`.

- `report.json` SHA256 : `9590e5e38065f9b141ea566c091600959e46652694bbf4fdd1b2ebe60a5af90e`.
- `outcomes.json` SHA256 : `4cdc09d3e26e4591bd084b85e4f2305fc79bf9c31c99d1bd291a46b3abe4c0a4`.
- Log local : `/tmp/rpg-bench-20261021.log` (non publié).

La [partie réelle de dix tours](../../docs/validation-2026-10-21.md) et le SSO authentifié sont des preuves d'intégration complémentaires. Ils ne remplacent pas les critères qualitatifs manquants.
