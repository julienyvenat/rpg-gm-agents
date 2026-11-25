# Choix du modèle de campagne

Le MJ choisit un modèle gratuit pour les **prochains tours de jeu** de sa campagne,
depuis le Hub. Le routeur, l'arbitre, le narrateur et la compression de mémoire
emploient ce choix. Les consultations du MJ humain, les propositions de personnages
et l'architecte d'univers conservent leurs modèles serveur. Les médias restent désactivés.

Le financement utilise exclusivement la clé serveur. Aucun secret personnel n'est
accepté ni exposé. Le réglage `null` conserve les modèles configurés par rôle au
niveau du serveur; les campagnes existantes gardent ce comportement.

L'opérateur publie `GM_AGENTS_MODEL_CHOICES`, une liste JSON de `{id,label}`.
Il vérifie préalablement auprès du fournisseur que chaque modèle supporte les
outils et les sorties JSON structurées. Le service exige OpenRouter officiel,
`GM_AGENTS_FREE_ONLY=true`, des identifiants explicites `:free` et un tarif
`LLM_PRICES` explicitement nul pour chaque entrée. Les limites de jetons, les
vérifications du coût réel et l'absence de fallback payant restent applicables.
Une liste vide ne propose aucun modèle supplémentaire; le défaut serveur reste utilisable.

`GET /api/v1/campaigns/{campaign_uuid}/model` exige une identité utilisateur,
`gm-agents:read` et le rôle MJ courant confirmé par le Hub.
`PUT` exige `gm-agents:write` et le même contrôle de rôle; son corps est
`{"model_id": "provider/model:free", "expected_version": 0}` (ou `model_id:null`).
La réponse contient `campaign_ref`, `model_id`, `effective_model_id` (le narrateur
pour le défaut), `choices:[{id,label}]`, `version` et `server_default`.
Une mise à jour concurrente renvoie 409; un modèle absent du catalogue renvoie 422.
Les jetons machines ne peuvent pas modifier ou consulter ce réglage.

Les deux tables additives `campaign_model_choice` et `turn_model_snapshot` sont
créées par le démarrage habituel. Chaque nouveau tour stocke sa sélection complète
et sa version dans la même transaction que son allocation. Le budget du tour
transporte cette copie, sans modifier le client LLM partagé. `turn.started` expose
le reçu `models` et `model_choice_version`, conservé dans le journal API et ses
relectures. Changer le réglage ne réécrit ni les anciens tours ni leurs reçus.
Un modèle retiré du catalogue bloque les nouvelles allocations utilisant ce choix;
le MJ doit choisir explicitement un autre modèle ou rétablir le défaut serveur.
