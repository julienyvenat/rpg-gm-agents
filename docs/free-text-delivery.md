# Livraison texte seul et gratuit strict

Décision utilisateur du 21 octobre 2026 : modèle configuré côté serveur,
aucune génération image/voix ; le choix du modèle par le MJ sera développé
séparément (tâche 20). Le banc qualitatif reste un diagnostic complémentaire,
pas une condition de livraison de ce périmètre.

## Configuration et protection

Définir `GM_AGENTS_FREE_ONLY=true`, `GM_AGENTS_MEDIA=off`, fournisseur
`openrouter`, URL canonique `https://openrouter.ai/api/v1`, les cinq rôles
`MODEL_*` sur des identifiants `:free` ou `openrouter/free`, avec prix entrée et
sortie explicitement nuls dans `LLM_PRICES`. Le Compose plateforme active le
mode strict par défaut ; la bibliothèque seule conserve son défaut historique.

La configuration est vérifiée au démarrage et avant chaque requête. Le
fournisseur refuse également les modèles dynamiques non gratuits avant HTTP.
Il exige les paramètres demandés et borne les prix prompt, completion et
request à zéro. Aucun modèle payant de secours n’est configuré. Une réponse
sans `usage.cost` nul, fini et explicite est refusée. Les prix configurés seuls
ne suffisent donc pas à déclarer une requête gratuite. Le refus peut survenir
après une réponse fournisseur : aucune écriture d’outil issue de cette réponse
n’est alors exécutée.

## Débit et indisponibilité

Un client partagé sérialise les requêtes gratuites avec au moins 3,1 secondes
après la fin de chaque tentative, avant la suivante. Cette limite vaut pour **un processus**, pas pour tous les
clients d’une même clé ni plusieurs réplicas. Le quota journalier du compte
reste indépendant et doit être surveillé.

Une réponse HTTP 429/502/503/504 explicitement rejetée peut être retentée une
seule fois avec le délai `Retry-After` borné à 30 secondes ;
un délai supérieur annule le retry. Sans en-tête exploitable, le délai vaut
3,1 secondes, également utilisé comme minimum. L’attente précède une nouvelle vérification des droits,
de la configuration et une nouvelle réservation du budget. Les timeouts, les
réponses réussies et les appels d’outils ne sont pas rejoués. Une indisponibilité
persistante reste visible à la table ; elle ne déclenche aucun achat ni modèle
payant de secours.

Le support réel de JSON Schema, des outils et des paramètres varie selon les
routes gratuites. La recette doit exercer les appels de l’application avec le
modèle configuré, même si le catalogue annonce ces capacités. Les sondes seules
ne valident pas une partie complète.

## Réponse finale et travail borné

Quand le modèle termine ses outils avec un JSON déjà conforme au schéma de
résolution, l’arbitre le réutilise après les mêmes validations de preuves, jets,
références et effets. Un contenu non conforme suit le chemin structuré habituel.
Cela évite un échange redondant dans ce cas ; aucun gain live global n’est
présumé. Les refus et erreurs restent visibles et ne deviennent pas des succès.

## Vérification

Tests ciblés arbitre/gratuit/client :104PASS ; suite finale hors services réels :
516PASS,9skips déclarés. Revues indépendantes : garde de
prix, nouvelle autorisation après attente et absence de rejeu des outils.
Les résultats live, y compris les échecs de disponibilité, sont conservés dans
le rapport de livraison plateforme. Aucune garantie de disponibilité du modèle
gratuit n’est déduite des tests unitaires.

Références fournisseur : [limites](https://openrouter.ai/docs/api_reference/limits),
[sélection et prix des fournisseurs](https://openrouter.ai/docs/guides/routing/provider-selection),
[route gratuite](https://openrouter.ai/openrouter/free).
