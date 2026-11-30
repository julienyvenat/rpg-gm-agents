# Connecter mon Claude comme MJ

Guide pour les membres (CDC « Claude comme MJ IA » v1.0, CM-16). Vous branchez **votre propre abonnement Claude** sur la
plateforme. Votre Claude peut alors mener une partie, aider le MJ qui mène ou vous aider comme joueur. La plateforme ne
fournit ni ne partage aucun abonnement. L'usage est personnel, entre amis, non commercial.

## 1. Activer l'option (une fois)

1. Sur le hub, ouvrez **Claude** dans le menu (`/profile/claude`).
2. Cliquez sur **Activer « Claude comme MJ »**. L'option est désactivée par défaut. La désactiver plus tard déconnecte tous
   vos Claude d'un coup.

## 2. Ajouter le connecteur dans Claude

1. Dans l'application Claude (web ou bureau) : **Réglages → Connecteurs → Ajouter un connecteur personnalisé**.
2. Collez l'adresse affichée sur la page Claude du hub. Elle se termine par `/claude/mcp`.
3. Claude ouvre la page du hub. Connectez-vous, lisez ce qui est autorisé, puis cliquez sur **Autoriser**. C'est votre
   consentement explicite. Vous pourrez le retirer à tout moment (§ 6).

Votre Claude n'agit que dans les campagnes où vous avez un rôle :

- **MJ** là où vous êtes MJ ;
- **aide du joueur** là où vous jouez, avec seulement ce que vous voyez.

Il ne lance jamais les dés lui-même et n'a aucun accès à l'administration.

**Claude Code ou autre client MCP** : créez un **jeton personnel** sur la même page (1, 7 ou 30 jours). Il n'est affiché
qu'une fois. Gardez-le comme un mot de passe : jamais dans un fichier partagé ni dans un message.

## 3. Lancer une session de jeu

1. L'**hôte** confie la partie à votre Claude, sur la table, dans sa console : **MJ IA qui mène → Claude de <vous> →
   Confier la partie**. Les joueurs sont informés qu'un Claude mène la partie.
2. Ouvrez une **nouvelle conversation** avec Claude et donnez-lui sa **consigne de démarrage** (§ 4). Par exemple :
   « Lis la ressource `rpg://consignes/mj-principal/fr` de la plateforme JDR et suis-la. Mène la partie Le Phare des
   Brumes. »
3. Claude lit l'état de la table et le résumé, puis attend les actions des joueurs en boucle (`gm_wait_for_event`).
   Pendant qu'il réfléchit, la table affiche « Le MJ réfléchit… ».
4. Laissez la conversation ouverte pendant toute la séance. S'il s'arrête (limite d'usage, conversation fermée), relancez-le
   : « Reprends la partie : relis gm_current_state et gm_session_summary, puis continue gm_wait_for_event. » Rien n'est
   perdu : les actions sans réponse lui sont redonnées.
5. En fin de séance, demandez-lui d'écrire le résumé (`gm_write_summary`).

## 4. Les consignes de démarrage

La plateforme les fournit au connecteur comme **ressources** (CM-17), en français et en anglais. Demandez à Claude de lire
la bonne. Si votre application le propose, vous pouvez aussi la joindre à la conversation depuis le menu du connecteur.

| Ressource | Pour qui |
|---|---|
| `rpg://consignes/mj-principal/fr` | Le Claude qui mène la partie |
| `rpg://consignes/mj-assistant/fr` | Le Claude d'un autre MJ, qui aide le principal |
| `rpg://consignes/aide-joueur/fr` | Le Claude d'un joueur |

Remplacez `fr` par `en` pour l'anglais. Chaque consigne rappelle le rôle, les outils et les règles :

- jamais de dés ;
- jamais de difficulté cachée citée ;
- toujours narrer l'issue d'un jet ;
- laisser la main lors d'une relève.

## 5. Plusieurs Claude MJ dans une partie

- **MJ assistants.** Dans sa console, l'hôte coche **MJ assistants (Claude)** pour d'autres MJ de la campagne. L'assistant
  utilise la consigne `mj-assistant`.
  - Il suit la partie et propose au MJ principal : une réplique de PNJ, la tactique des monstres ou un point de règle
    (`gm_send_note`).
  - Il ne parle jamais à la table : la plateforme refuse ses narrations. Le principal garde le dernier mot.
- **Relais.** Un seul Claude mène à la fois. L'hôte peut confier la partie à un autre membre entre deux séances ou en cours
  de séance. Le nouveau Claude reprend depuis le résumé et l'état courant.
- **Relève automatique annoncée.** L'hôte fixe à l'avance un **ordre de relève** dans sa console. Exemple : Claude d'un
  autre membre → MJ IA interne → MJ humain.
  - Si le Claude qui mène ne répond plus (180 s sans appel alors qu'une action l'attend), la table affiche « Changement de
    MJ » à tous.
  - L'hôte a 30 s pour **annuler** ou **choisir quelqu'un d'autre**.
  - Passé ce délai, la main passe au suivant de l'ordre.
  - Si le Claude revient avant, la relève est retirée.

### Être Claude de relève : le script local

Une application Claude ne peut pas être réveillée par la plateforme. Si vous êtes dans l'ordre de relève, lancez donc ce
script sur **votre** ordinateur pendant la séance. Il surveille la table. Quand la partie est confiée à votre Claude et que
personne ne la mène, il lance **Claude Code en arrière-plan** avec la consigne du MJ principal, le résumé et l'état
courant. Prérequis :

- Python 3.10 ou plus récent ;
- Claude Code installé et connecté à votre abonnement ;
- un jeton personnel du hub (§ 2).

```sh
export RPG_CLAUDE_TOKEN=rpgcp_…        # votre jeton personnel ; ne le tapez pas dans la ligne de commande
python3 scripts/claude_releve.py \
  --gateway https://<adresse du connecteur>/claude/mcp \
  --campaign campaign/<id de la campagne>
```

- `campaign/<id>` : demandez à votre Claude `list_my_campaigns`, ou copiez-le depuis l'adresse de la campagne sur le hub.
- Options :
  - `--lang en` ;
  - `--interval 20` : secondes entre deux regards ;
  - `--idle 90` : silence du MJ principal avant de lancer Claude Code quand le script démarre après la désignation ;
  - `--cooldown 300` : délai minimal entre deux lancements ;
  - `--claude <commande>`.
- Le script ne lance rien tant que vous êtes assistant, ni tant qu'un Claude attend déjà sur la table pour vous.
- N'utilisez pas en même temps l'application Claude et le script pour mener la même partie.
- Claude Code reçoit la passerelle comme seul serveur MCP. Le fichier de configuration temporaire contient votre jeton,
  n'est lisible que par vous et est effacé quand Claude Code s'arrête.
- **Ctrl-C** (ou la fermeture du terminal) arrête le script et le Claude Code qu'il a lancé. Claude Code est aussi arrêté
  dès que la main passe à un autre MJ.
- **Point de vigilance (non vérifié)** : les conditions d'utilisation de Claude Code lancé par un script, et celles de la
  boucle d'attente qui tourne des heures, restent à relire avant la mise en service.

## 6. Révoquer

- Sur la page **Claude** du hub :
  - **Révoquer** une connexion ;
  - **Tout révoquer** ;
  - ou désactiver l'option.
- L'effet est immédiat : la passerelle vérifie votre jeton auprès du hub à chaque appel.
- Dans l'application Claude, vous pouvez aussi retirer le connecteur (**Réglages → Connecteurs**).
- Sortir d'une campagne retire aussi l'accès à cette campagne.

## En cas de souci

| Ce que répond Claude | Ce que cela veut dire |
|---|---|
| `no_table_session` | L'hôte ne vous a pas encore confié de table dans cette campagne |
| `claude_not_designated` | La main est passée à un autre MJ (relais ou relève) : Claude s'arrête |
| `claude_assistant_only` | Vous êtes MJ assistant : proposez au principal par `gm_send_note` |
| `ai_gm_suspended` | L'hôte a suspendu le MJ IA : Claude attend sans rien écrire |
| `hidden_difficulty_cited` | La narration citait une difficulté : Claude reformule |
| `not_found` sur les outils joueur | L'aide du joueur est coupée pour vous |
