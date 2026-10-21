# Revue — comptage des réponses inutilisables

Une réponse HTTP200 peut consommer des jetons même si son enveloppe ou ses
arguments d’outil sont invalides. La réservation était libérée sur cette erreur.
Trois régressions reproduisaient ce remboursement avant correction.

L’adaptateur lit désormais l’usage avant le contenu et transporte des métadonnées
privées sur ses erreurs. Le client impute l’usage valide, ou la réservation entière
si l’usage est absent/invalide. Les compteurs sont des entiers exacts bornés à
2³¹−1 avant calcul/persistance ; cette validation couvre aussi les réponses
normales des autres adaptateurs. Une sortie structurée déjà comptée ne l’est pas
deux fois. Les rejets HTTP explicites restent libérés et les règles de retry
restent inchangées. Aucun effet métier n’est appliqué sur réponse rejetée.

Validation du 21 octobre2026 :

- Régressions comptage, client, garde gratuite et conventions :91PASS.
- Revue indépendante finale :118tests ciblésPASS, après9sondes adversariales
  de première revue (compteurs, facturation, dépassements, confidentialité).
- Suite hors services réels :530PASS,9SKIP déclarés,81,41s.

La nouvelle ligne `llm.response.failed` n’enregistre que rôle/modèle/phase et
compteurs autorisés. L’erreur API conserve son détail de raison, sans métadonnées
privées. Le coût calculé avec les prix configurés ne remplace pas une facture.

La recette réelle `20261021-221305` utilisait GM4e3a179 avant cette correction :
ses métriques brutes ne sont pas recalculées. Cette revue ne valide pas la
fiabilité du fournisseur gratuit, ni le déploiement en production.
