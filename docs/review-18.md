# Revue indépendante18 — synchronisation du roster

Commit examiné : `dd76461`. **PASS fonctionnel et sécurité**.

Lecture des routes, garde17 réutilisée, révision persistante et migration additive, reçu atomique, verrou commun start/sync et revalidation de la session/révision sous transaction. La synchronisation ne modifie que character_ids/character_names et la révision ; mémoire, budgets, liaison, tours, dés, effets et consultations sont conservés. Aucun rôle/nom/roster fourni par navigateur ne fait autorité. Les routes restent réservées au MJ courant ou service/table sous run avec délégation explicite.

Les lectures sources sont encadrées par contexte/empreinte/allocations/rôle/expiration actuels ; changement pendant validation annule sans muter. CAS et verrou refusent tour actif, synchronisation concurrente et démarrage sur ancienne révision. Le replay du reçu exige encore l’autorisation actuelle et ne relance pas de tour.

Vérification indépendante : `tests/test_table_roster.py tests/test_review17.py tests/test_table_bridge.py` **11PASS en4,59s**, couvrant révision/reçu/restart, stale-start, verrou pendant lectures, tour persistant sans verrou mémoire, rollback de validation et les deux probes de sécurité17.

Preuve réelle fournie par le développeur et relue : `tests/test_table_roster_real.py` **1PASS en84,82s**, vrais hub/characters/table/rules/codex/media, LLM seul scripté, fournisseur HTTP ordinaire. Création/rattachement PJ et retrait/réinvitation/assignation par API, présence par domaine Sessions réel, aucune association SQL ; nouveau PJ autorisé après sync et ancien refusé. Soin commité, dés, événements/mémoire/budgets/consultation inchangés, conflit tour actif, retry/restart et droits/révocation/panne. Aucune seconde pile lancée par le reviewer pendant la preuve proxy table07 concurrente.

Une consultation ancienne garde son empreinte17 : POST409 après changement de roster, reçu conservé. Le parcours exige init MJ puis synchronisation MJ explicite, sans recréation de session. Une instance active reste requise. Le PASS18 ne clôture pas table07 ni la validation v1 globale14.
