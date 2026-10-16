# Revue indépendante17 — pont table

Commits examinés : `827e252` puis `44fdafa`. **PASS fonctionnel et sécurité** après correction des deux P2 reproduits indépendamment.

Les probes `tests/test_review17.py` vérifient désormais le refus si le JWT expire pendant les lectures distantes et si le roster change pendant `get_character`. Le bridge recharge le contexte après les sources, relit allocation machine et rôle humain, compare l’empreinte et contrôle expiration/scope après chaque await avant Authority.

La délégation reste limitée à service/table, scope run et humain explicite ; campagne/univers/édition, présence, propriétaire et mode sont vérifiés. Les routes admin et autres machines restent refusées. SSE/relecture portent visibilité explicite et identifiants stables ; les consultations privées ont des reçus persistants. Les callbacks gardent LLM/outils de lecture avant/après attente. L’annulation persistante arrête les effets restants, conserve le reçu d’une mutation déjà commise et ne prétend aucun rollback.

Validation indépendante sur `44fdafa` :

- `tests/test_review17.py tests/test_table_bridge.py` : **6PASS en2,40s**.
- `tests/test_table_bridge_guards.py` : **3PASS en0,92s**, résultat LLM expiré non livré mais facturé, secret de lecture refusé, reçu d’effet conservé sans effet suivant.
- `tests/test_table_bridge_real.py` : **1PASS sans skip en127,55s**. Vrais services hub/table/rules/characters/codex/media, LLM seul scripté ; fournisseur HTTP HubTokenProvider ordinaire avant/après restart, sans FileTokenProvider. Création/lookup/idempotence, deux campagnes, scopes/audiences/identités, SSE/dés/replay, trois consultations privées, annulation active et vrai soin commité conservé, changement mode/roster pendant LLM, exclusion/révocation/panne.
- `git diff --check` : PASS. Le développeur annonce en complément85 tests API/consult/MCP/LLM PASS.

L’initialisation est une commande MJ explicite avec le roster actif exact. L’ajout ultérieur d’un PJ au roster reste refusé avant LLM par le snapshot `character_ids` ; cette limite est prouvée et cadrée dans le ticket18 de synchronisation MJ idempotente, dépendance de table07/10. Elle ne justifie ni recréation de session ni élargissement de scope. Les tours/effets historiques doivent être préservés.

Une instance active reste requise par le contrat. Le PASS17 ne clôture pas le pont table07, la synchronisation18, ni la validation v1 globale14.
