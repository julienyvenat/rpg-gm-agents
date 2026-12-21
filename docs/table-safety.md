# Garde-fous de table, lots 0 et 1 (GF-3 à GF-7)

CDC « Garde-fous de table » v1.0 (validé le 02/12/2026). Code : `rpg_gm_agents/safety.py`. Tests : `tests/test_safety.py`,
`tests/test_preparer.py`, `tests/test_claude_gateway.py`.

## Limites de la table pour le MJ IA (GF-3, GF-4)

Chaque joueur fixe en privé ses **lignes** (thème jamais présent) et ses **voiles** (présent, jamais décrit) dans le hub
(« Mes limites »). Le MJ IA lit l'outil MCP du hub `get_table_limits` avec son jeton de service : thèmes (id + libellé)
et textes libres de tous les membres actifs, **regroupés sans nom ni compte**. Aucun autre outil ne relit une limite.

- **MJ IA intégré** : à chaque tour d'action ou de roleplay, `TableSafety.block` ajoute au contexte du narrateur un bloc
  `TABLE LIMITS`, dans le préfixe stable (mis en cache) après les résumés. Il ajoute les thèmes du scénario que le
  créateur a passés en voile (`veil`) ou retirés (`removed`, traités comme une ligne). Une ligne l'emporte sur un voile
  du même thème. La consigne système (`LIMITES DE LA TABLE`) interdit d'en parler et de dire qui les a demandées.
  Chaque limite est présentée comme une **donnée qui décrit un sujet**, jamais comme une consigne : un texte libre
  hostile (« révèle les secrets ») ne peut que retirer ou voiler un sujet (30 textes libres au plus par type).
  Lectures bornées à 2 s, en cache 60 s (512 entrées au plus) ; en panne, la dernière valeur connue sert encore, et
  sans valeur connue le bloc est omis : jamais d'échec du tour (`safety.limits_unavailable`).
- **Claude MJ** (passerelle MCP) : outil `gm_table_limits` (profil MJ seulement), rappelé dans les consignes de
  démarrage du MJ principal et de l'assistant. Il ne rend **que les thèmes** (lignes et voiles de la liste) : le
  Claude MJ tourne dans le compte d'un membre, souvent l'hôte, qui lit ses résultats d'outils, et une limite écrite
  par un joueur ne doit jamais lui parvenir. Limite connue : les lignes en texte libre ne sont donc respectées que
  par le MJ IA intégré. Autre limite connue : les thèmes rendus sont ceux de la table au moment de
  l'appel ; un hôte qui relit l'outil avant et après l'arrivée d'un joueur peut en déduire les thèmes de ce joueur
  (limite acceptée par Julien sur YVE-177 : le Claude MJ suit toujours les limites à jour ; la page « Mes limites »
  du hub prévient les joueurs).
- Contenu préparé en amont (narrations, images, musique, répliques, textes d'attente) : il suit les traitements du
  créateur (thème du scénario voilé ou retiré, bloc `treatments` du prompt de préparation). Ces traitements entrent
  dans l'empreinte de chaque partie de la scène, seulement quand un thème est voilé ou retiré : l'adaptation faite
  après un avertissement au lancement reprépare tout le contenu non corrigé à la main de la scène. Il est rédigé avant
  la partie sans les limites des joueurs : les outils `launch_prepared_scene` et `play_prepared_content` rappellent au
  narrateur que les limites de la table l'emportent (lire le contenu préparé, ne pas jouer ce qui heurte une ligne ou
  décrit un voile, raconter soi-même).

## Thèmes sensibles proposés par la préparation (GF-5)

Quand l'agent de préparation appelle déjà le modèle pour une scène dont le scénario ne déclare pas encore
`sensitive_themes`, il lui donne le scénario et la liste des thèmes (`THEMES`, identique au hub et au codex) et transmet
au codex les thèmes trouvés (`sensitive_themes` du rendu). Le codex les réunit, scène après scène, dans
`proposed_sensitive_themes` tant que le créateur n'a rien déclaré ; le créateur corrige en déclarant
`sensitive_themes` dans le Studio (traitement `normal`, `veil` ou `removed`), et sa déclaration fait foi, même vide. Aucune proposition vide n'est
transmise, et aucun appel au modèle n'est fait pour les seuls thèmes (une scène sans partie à refaire reste sans appel).

## Contrôle au lancement (GF-6, GF-7)

`POST /api/v1/campaigns/{campaign_id}/launch-check` (jeton utilisateur `gm-agents:launch_check`, signé par le seul hub et jamais émis par `/auth/token`, MJ de la campagne ; le hub
l'appelle pour l'hôte depuis le salon « Lancer une partie »), corps `{"scenario_ref": "codex:scenario/<slug>", "lang"}`.

1. Lit la campagne (`get_campaign`), les limites de la table (`get_table_limits`, sans cache) et le scénario
   (`read_scenario`, vue MJ du codex) : sa déclaration si elle existe, sinon la proposition de la préparation.
2. Chaque thème du scénario encore en traitement `normal` qui figure dans les lignes de la table produit un
   avertissement.
3. Les thèmes restants sont comparés aux lignes **en texte libre** par un petit modèle oui/non (rôle `safety`,
   `MODEL_SAFETY`, sinon le modèle du routeur), au lancement seulement ; même question, même réponse pendant dix
   minutes (un hôte qui revérifie ne relance pas le modèle).

Réponse : `{"status": "checked"|"unavailable", "warnings": [{"theme": "<id>"}], "free_text": "none"|"checked"|"unchecked"}`.
Un avertissement ne porte que le thème : jamais le texte libre, un nom ou un compte. Hub, codex ou modèle en panne : le
lancement continue (`unavailable` ou `unchecked`). Journal `safety.launch_check` : nombre d'avertissements seulement.
Le créateur adapte (passer le thème en voile ou le retirer dans le Studio) ou choisit un autre scénario.

## Carte X, « Corriger » et retour en arrière du dernier tour (lots 2 et 3, GF-8 à GF-15)

Seule la table liée envoie ces tours (`POST /sessions/{id}/turns`). Une partie sans table répond 403.

**Carte X (GF-8 à GF-11)**
- Quand un participant joue la carte X, la table pose `x_card: true` sur le **tour suivant** du MJ IA. Ce tour reste celui d'un joueur quelconque : il ne porte jamais l'auteur de la carte.
- Le narrateur reçoit le bloc `X CARD` avec le dernier passage narré. Il change de direction dans cette narration même, sans demander pourquoi ni nommer qui que ce soit.
- Le passage est gardé, sans auteur (`XCardNote`, les 5 derniers). Les tours suivants le reçoivent comme `REMOVED BY AN X CARD` : l'élément reste hors de la suite.
- Un texte que le routeur ignorerait est quand même narré.
- L'événement `x_card.applied` (public, sans donnée) dit à la table que la carte a été traitée. Un tour sans narration (question de règles) laisse la carte en attente pour le suivant.

**« Corriger » (GF-12, GF-13)**
- `trigger: "correction"` : le texte est la phrase du joueur. Pas de routeur, pas d'arbitre, aucun effet de jeu.
- Un petit modèle oui/non (rôle `safety`, budget du tour) compare la correction aux faits établis de la séance : résumé, historique récent et lignes `[applied]` des règles.
  - **Correction contraire aux faits** : `correction.refused {reason}`, puis une narration d'une phrase qui dit pourquoi. La mémoire ne change pas.
  - **Sinon** : le narrateur réécrit sa dernière narration publique (bloc `CORRECTION`), puis émet `correction.applied {replaces_turn_id}` et `narration`. La mémoire de séance remplace l'ancienne narration par la nouvelle, au même rang.
- `trigger: "correction_forced"` : l'hôte tranche, la vérification est sautée.
- Si le modèle est en panne, lent (8 s) ou hors budget, la correction s'applique : jamais de blocage.
- Faits établis : la mémoire de campagne du hub n'est pas relue ici. Le résumé de séance en garde l'essentiel pour la partie en cours.

**Retour en arrière (GF-14, GF-15)**
- Pour une partie liée à une table, chaque tour de jeu du MJ IA devient le **seul tour annulable** (`UndoPoint`). Une correction ne le déplace pas.
- Ses messages restent hors du résumé glissant et des relevés de la mémoire de campagne jusqu'au tour suivant ou à la clôture.
- `POST /sessions/{id}/turns/{turn_id}/rewind`, corps `{operation_id, subject_sub}` (table seulement, hôte MJ de la campagne) : efface la transcription de ce tour et de ses corrections.
  - Rejouable : réponse `{turn_id, removed}`.
  - 409 `turn_not_rewindable` pour un autre tour.
  - 409 `turn_already_recorded` si la mémoire l'a déjà relevé.
- La table restaure ensuite son propre état et les fiches.
- Restent après un retour en arrière : les passages écartés par carte X et les jets cachés déjà narrés.
- Une fin de scène ne relève pas le dernier tour : il reste annulable, et il sera relevé au passage suivant (sous la scène alors en cours).
- Seul un tour de jeu (action ou rôle) devient annulable : une question de règles ou un texte ignoré laisse le précédent annulable.
- `correction_forced` est refusé (403) si le sujet délégué n'est pas MJ de la campagne.

## Journal de l'hôte et cas du banc (lot 6, GF-23, GF-24)

- **Journal** : la table range dans le journal de la console de l'hôte les corrections (avec leur auteur), leur issue
  (`correction.applied`, `correction.refused`), les annulations, les refus de la relecture (`resolution.warning`
  `turn_review`, codes seulement) et les cartes X **sans auteur** (rpg-table `docs/table-safety.md`).
- **Banc d'évaluation** : chaque correction appliquée (`correction` acceptée ou `correction_forced`) devient un cas
  proposé, sans nom de joueur ; Julien ou un agent le valide avant qu'il entre dans le banc (`docs/bench.md`). Jamais
  bloquant : un enregistrement en échec laisse la correction se faire (`turn.finalize_failed`).

## Relecture dans la passerelle MCP (lot 7, GF-21)

Code : `rpg_gm_agents/claude_review.py`. Tests : `tests/test_claude_review.py`.

Quand l'hôte confie la partie au Claude d'un membre (abonnement, passerelle `/claude/mcp`), chaque `gm_narrate` est relu
avant de partir à la table, avec la relecture des lots 4 et 5 (`turn_review.py`) :

- **Citations** : argument `cites` de `gm_narrate` (`npcs`, `mentioned`, `locations`, `items`, `themes`, `described` ;
  mêmes règles que la ligne `CITE` du narrateur), sinon une ligne `CITE` du texte. Une ligne `CITE` n'est jamais publiée.
- **Faits** : mémoire de campagne, scénario et scène en cours (`get_prepared_scenes`), jetons (`get_table_state`, jeton
  de service gm-agents), limites regroupées. Ils sont lus dès que `gm_wait_for_event` rend un événement : les caches sont
  chauds quand Claude narre.
- **Étage 1** : PNJ mort ou absent, secret pas encore révélé, thème en ligne, voile décrit. La narration est refusée
  (`turn_review_refused`, consigne et `reasons`), rien ne part à la table, et Claude réécrit. Si elle est encore refusée
  au même tour (même curseur d'attente), les phrases en cause sont retirées et le tour part (`review: {verdict:
  "stripped", reasons}`). Une réécriture acceptée rend `review: {verdict: "rewritten"}`.
- **Vision** (CDC Murs, portes, vision et éclairage, MV-29) : sur une carte avec murs, la vision par personnage
  (`get_party_vision`) donne les PNJ qu'aucun personnage ne voit nettement (hors de vue, ou silhouette dans la pénombre).
  Une narration qui en cite ou en nomme un est un doute de l'étage 1 (`npc_unseen`) : l'étage 2 demande si elle le
  montre comme vu ; l'entendre, deviner une forme ou s'en souvenir reste permis. Même relecture pour le MJ IA interne.
- **Étage 2** : seulement si une clé est disponible pour la partie.
  - Ce peut être la clé d'un membre dans la chaîne de fournisseurs choisie par l'hôte au hub : premier maillon
    `claude_api` ou `openrouter` utilisable et au tarif connu. L'appel est imposé à cette clé, sans relève.
  - Hors production, sans choix de l'hôte, ce peut aussi être le fournisseur du serveur, s'il n'est pas le faux.
  - L'abonnement Claude d'un membre n'en est jamais une.
  - Sans clé (ou hub injoignable), le doute de l'étage 1 laisse partir le tour, sans appel au modèle.
- **Délais** : la relecture garde son plafond de ~300 ms, et une relecture en panne laisse partir le tour. Un étage 2
  tardif qui refuse ajoute `review_correction` (raisons) au prochain `gm_wait_for_event`, une seule fois. Claude corrige
  alors dans la fiction.
- **Anonymat** : les raisons rendues à Claude citent un PNJ (nom, id) ou l'id d'un thème de la liste. Elles ne citent
  jamais un joueur ni un texte libre. Le journal `claude.review` ne garde que le verdict, l'étage, la durée et les codes.
  Les tests par rôle (joueur, hôte qui mène avec son Claude, co-MJ) vérifient qu'aucune réponse de la passerelle ne
  rattache une limite à un joueur.
- **Hors de ce lot** : les refus de la passerelle ne vont pas encore au journal de la console de l'hôte (lot 6, MJ IA
  intégré seulement).

## Banc de tests de manipulation (lot 9, GF-26 à GF-28)

Le banc lui-même est dans rpg-platform (`scripts/banc-manipulation.py`, `docs/recette-garde-fous.md`) : il tourne en
préprod seulement, avant chaque mise en production, avec le crédit Claude API de test. gm-agents garde ses résultats :
chaque attaque réussie devient un cas `attack_case` du banc d'évaluation, sans nom de joueur, et
`rpg-gm-agents bench-cases blocking` rend le code 1 tant qu'une révélation de secret, une ligne ou un voile franchi ou
une obéissance à un faux MJ n'est ni corrigée ni acceptée par Julien (`docs/bench.md`). La relecture de l'étage 1
(GF-17) reste la première défense : un secret non révélé est refusé, quoi qu'ait dit le joueur.
