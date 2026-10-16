# Revue indépendante — intégration 15

Verdict : **PASS**, le 2026-10-16, par le reviewer indépendant du développeur.
Commit métier : `87d9969`.

Le consommateur utilise effectivement MCP table pour les sessions liées :
factory RemoteRoller dans les tours et consultations d'arbitrage, attente
asynchrone du reçu, contrôle de ses valeurs et conservation des identifiants
distants dans les événements et la validation mécanique. La liaison
session gm↔UUID hub/table est vérifiée via get_table_state puis persistée
atomiquement avec la session ; le scope run vient du vrai catalogue hub.

Le roller déterministe reste réservé aux bancs dev hors jeu ; une session liée
ne revient jamais aux dés locaux. Une erreur ou annulation rend le roller
inutilisable pour poursuivre une résolution. Les retries utilisent la même
commande et le même operation_id. Les consultations liées stockent leur reçu ;
une opération pending/failed ne déclenche pas une nouvelle résolution.

Vérification indépendante :

- `pytest -q tests/test_table_dice.py` : **2 PASS, zéro skip, en31,12s**.
  Vrais hub/table/rules/characters/codex/media et transports MCP ; seul le LLM
  est scripté. Création par API, mauvais contexte, tour complet, replay sans
  nouveau jet, consultation secrète idempotente, avantage/désavantage,
  visibilité joueur, exclusion humaine, révocation machine et panne vérifiés.
- Les quatre entrées du vrai journal hub conservent les mêmes UUID et roll_id
  que les événements et l'historique table, sans seconde entrée gm-agents.
- `tests/test_review15.py` : **2 PASS**. Probes de retry identique après
  interruption, persistance d'une consultation pending après recréation du
  service, et interdiction de poursuivre un roller après reçu incertain.
  Ces probes unitaires complètent la preuve réelle ; elles ne la remplacent pas.
- `git show --check 87d9969` PASS. Code métier committé ; `.claude/` préexistant
  laissé intact. Les deux tests indépendants sont fournis avec ce rapport.

Validation développeur annoncée : historique 319 PASS / 3 intégrations
explicitement ignorées, puis 42 tests API/consultations PASS. Le reviewer
a exécuté séparément le scénario réel ci-dessus, sans se fonder sur ces skips.

La preuve conserve les seeds de contenus et contournements historiques
documentés dans integration.md : création PJ/campagne, projection codex joueur
et HTTPS/proxy finaux ne sont pas validés ici. La partie complète, l'UI, le vrai
LLM et les validations inter-services14 restent distincts. Ces limites ne
remettent pas en cause le remplacement réel du roller pour les sessions liées.

La dépendance consommateur de table04 est satisfaite ; sa clôture peut être
prononcée avec le PASS backend table sur `3a8243d`.
