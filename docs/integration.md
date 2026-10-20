# Intégration contre les VRAIS services frères

`tests/test_real_services.py` joue un tour IA complet contre les vrais serveurs MCP de rpg-rules, rpg-characters, rpg-codex et
rpg-media, avec les jetons du vrai rpg-hub. **Seul le modèle de langage est scripté** (fournisseur `fake`) ; le monde est réel.

## Lancer

```bash
.venv/bin/python -m pytest -q tests/test_real_services.py        # ~25 s ; 3 tests
GM_AGENTS_SKIP_REAL_SERVICES=1 .venv/bin/python -m pytest -q      # ignorer explicitement
```

Prérequis (sinon les tests sont **ignorés**, jamais en échec) : les dépôts frères `rpg-hub`, `rpg-rules`, `rpg-characters`,
`rpg-codex`, `rpg-media` à côté de celui-ci (`../rpg-*`), chacun avec son `.venv` (`../rpg-X/.venv/bin/python`), les données SRD
de rpg-rules (`../rpg-rules/data/dnd5e/srd-5.2.1`) et l'accès réseau pour `pip install --target` de `argon2-cffi`, `alembic`
et `psycopg` dans un dossier temporaire (le venv du hub n'a pas alembic ; même méthode que `tests/test_hub_identity.py`).

## Ce que fait la pile (`tests/support/real_stack.py`)

Chaque service est lancé dans son **propre processus, avec son propre venv**, sur un port libre, base SQLite et données dans
un dossier temporaire (rien n'est écrit dans les dépôts frères) :

| Service | Lancement | Remarque |
| --- | --- | --- |
| hub | `tests/support/world_hub.py` (Python de gm-agents + sources du hub) | vrai émetteur de jetons ; campagne `campaign/<uuid>`, MJ `admin`, joueur `alice`, client `gm-agents` (grants : `rules:read`, `codex:read`, `characters:read/state`, `media:read/generate`) |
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

## Validation v1 (tâche 14, 2026-10-20)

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

## Blocages côté services frères (non corrigés ici : hors périmètre)

1. **Vue joueur du codex impossible avec les jetons du hub.** Le hub n'émet que des identités de service « MJ » (`register_service`
   n'accepte que `gm`) et le codex ne sert à un service que la vue complète (grant + rôle `gm`) : il n'existe aucun jeton service « joueur »,
   ni d'outil MCP de projection joueur (`preview-player` n'est qu'en REST). Conséquence : en tour IA (vue `player`), `get_location` /
   `search_lore` échouent proprement (`player_view_unavailable`, **fermé par défaut**, aucun secret n'atteint le modèle) et la narration se
   fait sans lore ; la lecture du codex n'est prouvée qu'en vue MJ (tour 4). Filtrer côté gm-agents à partir de la vue complète serait
   faux (les « révélations » par campagne ne sont pas visibles du client). À trancher : jeton service « joueur » côté hub + codex, ou
   outil MCP de projection joueur.
2. **Rattachement characters (résolu, characters14)** : le seed fournit `campaign_ref` à POST /characters,
   puis affecte le vrai PJ au roster par l'API du hub. Aucun rattachement SQL.
3. **characters → codex (résolu, characters14)** : le client characters dispose de son propre JWT `codex:read`
   et d'un grant d'univers/campagne ; les lectures portent `campaign_ref`. Aucun jeton propriétaire injecté.
4. **media** (résolu côté tests) : plus de `MEDIA_JWKS_FILE` ni de lanceur ; reste à valider derrière Traefik en HTTPS (smoke de la plateforme).
5. **Format des références** (résolu, tâche 16) : gm-agents accepte, stocke et renvoie `codex:universe/aria` comme le hub,
   characters et table ; la forme courte `universe/aria` reste acceptée temporairement et est normalisée. Seul l'appel au codex
   (MCP) utilise l'identifiant local `universe/aria`. Le scénario réel joue la partie avec la référence au format du hub.

## Non couvert

Synthèse vocale ; tour joueur avec lecture du lore sur le codex DÉPLOYÉ (nécessite la proposition codex) ; HTTPS Traefik. Le vrai modèle
est couvert par le banc `live` ([bench.md](bench.md)), pas par ces tests (modèle scripté).
