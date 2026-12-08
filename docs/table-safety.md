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
