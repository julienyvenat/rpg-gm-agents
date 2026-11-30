# Intégration contre les VRAIS services frères

## État courant — 8 novembre 2026

Le Hub, la projection joueur Codex, la création de personnage et la chaîne
Table/GM sont livrés. Les piles de test et de production coexistent sur des
noms Traefik séparés ; HTTPS/SSO/WebSocket et les parcours réels avec LLM
scripté ont été revérifiés. Les tableaux datés plus bas restent des preuves
historiques, pas une liste de blocages actuels.

La recette avec fournisseur réel attend une nouvelle clé OpenRouter (401 sur
la clé actuelle, remplacement reporté par Julien). Gratuit strict, modèle
serveur et texte seul restent obligatoires ; aucun PASS live présumé.
Les contextes publics de Table alimentent maintenant le narrateur, avec une
relecture après effets/démarrage du combat, sans noms ni identifiants cachés.


`tests/test_creator_real.py` utilise la même pile pour le profil « créateur d'univers » de la passerelle Claude (voir
[creator-profile.md](creator-profile.md)). Lancez-le avec `GM_AGENTS_CODEX_SRC=<chemin de rpg-codex>` pour tester des sources
du codex non installées.

`tests/test_real_services.py` joue un tour IA complet contre les vrais serveurs MCP de rpg-rules, rpg-characters, rpg-codex et
rpg-media, avec les jetons du vrai rpg-hub. **Seul le modèle de langage est scripté** (fournisseur `fake`) ; le monde est réel.

## Lancer

```bash
.venv/bin/python -m pytest -q tests/test_real_services.py        # ~25 s ; 3 tests
GM_AGENTS_SKIP_REAL_SERVICES=1 .venv/bin/python -m pytest -q      # ignorer explicitement
```

Prérequis (sinon les tests sont **ignorés**, jamais en échec) : les dépôts frères `rpg-hub`, `rpg-rules`, `rpg-characters`,
`rpg-codex`, `rpg-media` à côté de celui-ci (`../rpg-*`), chacun avec son `.venv` (`../rpg-X/.venv/bin/python`), les données SRD
de rpg-rules (`../rpg-rules/data/dnd5e/srd-5.2.1`) et les dépendances d’intégration du harnais (`argon2-cffi`, `alembic`, `psycopg`).
La fixture isole les bases et processus ; lire ses prérequis effectifs avant exécution.

## Ce que fait la pile (`tests/support/real_stack.py`)

Chaque service est lancé dans son **propre processus, avec son propre venv**, sur un port libre, base SQLite et données dans
un dossier temporaire (rien n'est écrit dans les dépôts frères) :

| Service | Lancement | Remarque |
| --- | --- | --- |
| hub | `tests/support/world_hub.py` (venv du hub s'il existe, sinon Python de gm-agents + dépendances installées ; sources du hub) | vrai émetteur de jetons ; campagne `campaign/<uuid>`, MJ `admin`, joueur `alice`, client `gm-agents` (grants : `rules:read`, `codex:read`, `characters:read/state`, `media:read/generate`) |
| rules | `rpg_rules.cli serve` | sans authentification (référentiel public) |
| codex | `rpg_codex.cli migrate` puis `serve`, `index-worker` | dev, SQLite, JWKS du hub |
| characters | `rpg_characters.cli serve` | dev, JWKS du hub, appartenance via le hub |
| media | `rpg_media.cli serve` (dev, JWKS et hub en HTTP loopback) | fournisseur `fake-image` (aucun appel payant) |

Seed (par les API des services, avec des jetons utilisateur du hub) : univers `universe/aria` (côté codex ; la partie et le hub
le désignent `codex:universe/aria`) + campagne liée + lieux
(`location/rusty-flagon` public, `location/hidden-vault` MJ avec `GM_SECRET`) + autorisation de service du codex pour
`service/gm-agents`, un magicien de niveau 1 (« Elarion ») créé par son joueur avec des choix calculés depuis le catalogue réel
(`tests/support/creation_choices.py`), état initialisé puis blessé (5 PV sur 8).

## Ce qui est prouvé (test 1)

Scénario en 4 tours (`harness.real_services` + `harness.play_script`, `HttpMcpBackend`, `HubTokenProvider`) :

1. **Sort** « Burning Hands » : routeur → arbitre lit `spell/burning-hands` chez rules, 2 jets réels, `rule.cited` avec licence
   CC-BY-4.0 et attribution SRD, effets : `spend_slot` **appliqué sur la vraie fiche** (emplacement 2 → 1, versions consécutives),
   dégâts PNJ proposés non appliqués ; narrateur (vue joueur) ; directeur de scène → `generate_image` chez le vrai media, job traité
   par son worker (`done`, asset produit).
2. **Potion** : `magic_item/potions-of-healing`, jet 2d4+2, `heal` appliqué sur la vraie fiche (PV bornés par le maximum réel).
3. **Question système** sans arbitrage.
4. **Tour en mode MJ humain** (vue MJ) : le narrateur lit le **vrai codex** (`get_location`, `search_lore` après indexation), secret
   MJ compris, aucun effet appliqué.

Test 2 : les 3 serveurs à jetons refusent (sans jeton, mauvaise audience, jeton invalide) ; test 3 : `rpg-gm-agents play` (CLI,
`harness.run_real`) sur le monde réel.

## Écarts de contrat relevés et corrigés dans gm-agents

- **Types d'entités de rules** : `equipment/longsword`, `magic_item/potions-of-healing` (pas `weapon/…`) ; le monde factice, le banc
  et les tests utilisent maintenant ces types.
- **Fiche characters** : pas de `armor_class`, de modificateurs ni de `spell_save_dc` ; PV max = `derived.hit_points` ; `spell_slots`
  est une liste de 9 entiers ; `data` (≈ 6,5 ko : choix, journal, provenance) faisait sauter `data` du prompt de l'arbitre, qui ne
  voyait donc **aucune caractéristique**. L'arbitre reçoit maintenant l'essentiel (`data.creation` : caractéristiques, classe, niveau,
  maîtrises, sorts, équipement) et la règle « DD = 8 + maîtrise + mod. » quand `spell_save_dc` manque.
- **Reçu d'effet** : les opérations d'état de characters ne renvoient pas de `receipt` ; l'`operation_id` (clé d'idempotence) en tient lieu.
- **Jeton invalide chez codex** : HTTP 401, que le SDK MCP aplatit en `MCPError -32603` ; classé à tort `upstream_unavailable`.
  Le statut HTTP est maintenant relevé sur le fil → `upstream_unauthorized`.
- **Vue joueur (défense en profondeur)** : le codex renvoie à un service la vue complète, avec `field_visibility` par champ ;
  `scrub_for_players` n'en tenait pas compte (un champ `body` non public d'une entité `players` passait). Il applique désormais la
  règle du codex (chemin et préfixes explicitement `players`, défaut MJ).
- **Harnais** : `harness.real_services` (injection du modèle factice sur un monde réel), `run_real(script, env)`, et attente des tâches de
  fond (média) entre les tours pour un script déterministe.

## Résultats historiques du 20 octobre (tâche 14)

Rejeu complet de `tests/test_real_services.py` avec les dépôts frères actuels (codex finalisé, hub, media, characters 14/16) :
6 tests, 5 passent, 1 ignoré explicitement (projection joueur du codex, voir ci-dessous).

| Exigence | État | Preuve |
| --- | --- | --- |
| `search_lore`, `get_location` (+ `get_npc`, `get_scene` côté catalogue) | OK en vue MJ ; vue joueur : refus fermé tant que le codex ne porte pas la proposition | test 1 |
| Vue joueur du codex | décision : argument MCP `view="player"` (codex seul), voir [player-view-codex.md](player-view-codex.md) ; côté gm-agents : `GM_AGENTS_CODEX_PLAYER_VIEW=projection` | test 4, prouvé contre un clone patché du codex (`GM_AGENTS_CODEX_SRC`), ignoré sur le codex actuel |
| Format des références univers | `codex:universe/<slug>` partout (hub, characters, table, gm-agents) ; **gm-agents est la frontière unique** vers le codex (`refs.codex_universe_id`, MCP `universe/<slug>`) | test 1 (partie jouée avec `codex:universe/aria`, lectures codex réelles, hub réel) |
| Publication de l'architecte | OK : `create_entity` x14 puis `update_entity` (liens de scènes) avec le jeton UTILISATEUR du hub ; jeton de service refusé ; tout est `gm` + `ai-draft`, invisible en vue joueur | test 5 |
| Couche API | OK : JWT utilisateur du vrai hub (JWKS), grant `rpg-hub:hub:membership` du client gm-agents, appartenance courante (un joueur exclu perd l'accès au tour suivant), propriété du PJ chez le vrai characters. **Défaut corrigé** : le hub n'émet que `gm-agents:read/write/run`, l'API exigeait `turn/consult/generate` (403 systématique pour un vrai JWT) | test 6 + `test_hub_scope_vocabulary_is_accepted_for_users_only` |
| Dettes frères | rattachement PJ→campagne (characters14) : résolu ; characters→codex avec jeton de service : résolu ; media : plus de lanceur ni de `MEDIA_JWKS_FILE` (media accepte le JWKS et le hub en HTTP loopback en développement) | pile réelle |
| HTTPS derrière Traefik | non rejoué ici : `scripts/platform.sh` lit le `.env` de production du dépôt racine ; non lancé pour ne pas risquer la prod | (voir rapport) |

## État au 21 octobre 2026

Les réserves « codex non déployé » et « HTTPS non rejoué » du tableau historique ci-dessus sont levées **sur la pile isolée rpgplat-test**. La troisième partie utilise les vrais services via Traefik/TLS, les JWT du hub, les clients `all_campaigns`, le modèle de test déjà configuré `openai/gpt-4.1-mini` et `GM_AGENTS_CODEX_PLAYER_VIEW=projection`.

- Dix tours complets ; dix recherches codex réussies en tour joueur avec projection ; noms de PNJ FR/EN résolus et vrai combat table avec dés persistants.
- Tous les services sollicités et identifiés dans leurs logs ; smoke HTTPS complet et UI hub Chromium 4/4 PASS, puis rejeu SSO réel characters/codex :401 anonyme → callback → `/auth/me`200 même sujet MJ, soit6/6PASS relus indépendamment (les deux anciens contrôles SSO ne prouvaient qu’une page anonyme).
- La fiche complète est lue zéro ou une fois par tour ; l'autorité reste relue fraîche via `get_character_authority`, sans activer de TTL.
- Nouvelle campagne : liaison `ready` après renouvellement normal du JWT de 300 s, sans réallocation ni rotation ; preuve complémentaire au résultat brut.
- Médias fixtures image/voix : PASS technique ; fournisseurs réels : bloqués par la politique gratuit seulement. Le défaut de remontée tardive des erreurs au MJ est corrigé et couvert.

Le rapport brut reste 71 PASS / 2 FAIL / 2 blocages produit : mauvaise assertion `combat.*` et délai JWT de seconde campagne, puis preuves complémentaires séparées. Détails et revues indépendantes : [validation plateforme](../../docs/validation-2026-10-21.md).

## Ce qui reste à valider

- Le modèle de production : `mistralai/mistral-small-2603` était limité en débit lors des mesures du 20 octobre ; le modèle de test n'est pas adopté automatiquement en production.
- Le banc qualitatif avec cinq répétitions sur le modèle choisi, critères de règles/narration/architecte compris. Une partie complète réussie ne prouve pas tous ces cas.
- Les médias réels et leur budget, ou une décision explicite de livraison avec médias désactivés.
- Le déploiement des révisions corrigées en production après accord, sauvegarde et revue du plan. La preuve HTTPS ci-dessus concerne le test isolé.

Aucun ancien blocage de rattachement characters, de JWT characters→codex, de format d'univers ou de projection codex ne doit être réintroduit comme tâche ouverte : ils ont leurs preuves techniques.
