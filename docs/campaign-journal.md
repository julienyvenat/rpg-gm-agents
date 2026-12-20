# Journal de campagne en PDF : textes (CDC « Exports PDF », lot 2)

Le hub met en page le journal (rpg-hub `docs/journal-pdf.md`) ; ce service lui donne les textes de la version demandée
et écrit les **textes de liaison** (introduction, une phrase qui mène d'un chapitre au suivant). Code :
`rpg_gm_agents/campaign_journal.py`, `rpg_gm_agents/agents/journal_book.py`. Tests : `tests/test_campaign_journal.py`.

## `POST /api/v1/campaigns/{uuid}/journal-texts`

Jeton **utilisateur** du membre qui exporte, scope `gm-agents:journal` : le hub seul le signe (il n'est jamais délivré
par `/auth/token`), un service reçoit 403. Membre courant de la campagne (contrôle au hub), sinon 404 ; version `gm` : MJ
courant seulement, sinon 403.

```json
{"version": "players", "lang": "fr",
 "chapters": [{"session_ref": "session/<uuid du hub>", "title": "La traversée"}]}
```

- `chapters` : séances jouées, dans l'ordre du livre (200 au plus, sans doublon : 422 `duplicate_chapter`).
- Version `gm` seulement : `chapters[].summary` (résumé MJ de la mémoire du hub), `npcs` et `places`
  (`[{name, text}]`). Pour la version `players`, tout texte envoyé est refusé (**422** `players_material_refused`) :
  aucun texte du MJ ne peut entrer dans cette version.

Réponse :

```json
{"version": "players", "lang": "fr", "intro": "…" ,
 "chapters": [{"session_ref": "session/<uuid>", "text": "…", "bridge": "…"}],
 "npcs": [{"name": "Maëlle", "text": "…"}], "places": [{"name": "Le quai", "text": "…"}]}
```

- Version `players` : `text` est le résumé joueurs de la séance (`campaign_recap`, rédigé à partir de la seule vue
  joueurs, MC-8), `null` s'il n'y en a pas ; `npcs` et `places` viennent des carnets automatiques
  (`notebook_auto_entry`, partie publique et projection joueur), une entrée par entité, la plus complète (la plus récente à longueur égale).
- Version `gm` : `text`, `npcs` et `places` sont vides, le hub garde ses propres textes.
- `intro` et `bridge` : écrits par le modèle de mémoire (`MODEL_MEMORY`, plafond `GM_AGENTS_MEMORY_MAX_*`) à partir des
  seuls textes de la version, dans la langue demandée. Mêmes textes, même version et même langue : réponse reprise de la
  table `journal_texts` sans nouvel appel. Modèle en échec, budget épuisé ou plus de 40 s : `null`, jamais une erreur.
  Le fournisseur factice (démo) écrit « Puis vint « titre ». ».
