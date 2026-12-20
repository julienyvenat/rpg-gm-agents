"""Journal de campagne en PDF, partie rédaction (CDC « Exports PDF », lot 2). Contrat : docs/campaign-journal.md.

Le hub assemble et met en page le livre ; ce service lui donne les textes de la version demandée :
- **version joueurs** (PDF-4) : les résumés joueurs des séances (`campaign_recap`, vue joueurs, MC-8) et les PNJ et
  lieux des carnets automatiques (`notebook_auto_entry`, partie publique et projection joueur seulement). Le hub n'envoie
  que les séances et leurs titres : aucun texte du MJ ne peut entrer dans cette version ;
- **version MJ** (PDF-5) : le hub envoie les résumés MJ de sa mémoire de campagne ; ce service n'y ajoute que les
  liaisons.
Dans les deux cas, le modèle de mémoire écrit l'introduction et les liaisons entre chapitres à partir des seuls textes
de la version. Une réponse déjà rédigée pour les mêmes textes est reprise sans nouvel appel (`journal_texts`). Modèle en
échec, budget épuisé ou trop lent : le livre sort sans liaisons, jamais en erreur.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any

from sqlmodel import Session, col, select

from rpg_gm_agents.agents import journal_book
from rpg_gm_agents.config import Limits
from rpg_gm_agents.db import CampaignRecap, JournalTexts, NotebookAutoEntry
from rpg_gm_agents.demo import is_demo
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.logging_utils import log_event

LINKING_TIMEOUT_S = 40  # le hub attend 50 s ; le journal complet doit tenir en moins d'une minute


class CampaignJournal:
    def __init__(self, *, engine, settings, llm) -> None:
        self.engine, self.settings, self.llm = engine, settings, llm

    def players_material(self, campaign_ref: str, sessions: list[str]) -> dict[str, Any]:
        """Résumés joueurs des séances demandées (UUID du hub) et PNJ et lieux connus du groupe."""
        with Session(self.engine) as db:
            recaps = db.exec(select(CampaignRecap).where(CampaignRecap.campaign_ref == campaign_ref,
                                                         col(CampaignRecap.hub_session_id).in_(sessions))).all()
            notes = db.exec(select(NotebookAutoEntry).where(NotebookAutoEntry.campaign_ref == campaign_ref,
                                                            col(NotebookAutoEntry.kind).in_(("npc", "place")))
                            .order_by(col(NotebookAutoEntry.updated_at).desc(), col(NotebookAutoEntry.id).desc())).all()
        texts = {row.hub_session_id: row.text for row in recaps}
        best: dict[str, NotebookAutoEntry] = {}
        for note in notes:  # par entité : le texte le plus complet du groupe, le plus récent à longueur égale
            if note.codex_ref not in best or len(note.content) > len(best[note.codex_ref].content):
                best[note.codex_ref] = note
        known: dict[str, list[dict[str, str]]] = {"npc": [], "place": []}
        for note in best.values():
            known[note.kind].append({"name": note.title, "text": note.content})
        for rows in known.values():
            rows.sort(key=lambda row: row["name"].casefold())
        return {"texts": texts, "npcs": known["npc"], "places": known["place"]}

    async def linking(self, campaign_ref: str, version: str, lang: str, chapters: list[dict[str, str]]
                      ) -> tuple[str | None, dict[str, str]]:
        if not chapters:
            return None, {}
        key = hashlib.sha256(json.dumps([version, lang, chapters], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        with Session(self.engine) as db:
            cached = db.get(JournalTexts, key)
            if cached is not None:
                return cached.intro, dict(cached.bridges)
        cfg = self.settings
        budget = SessionBudget(Limits(cfg.memory_max_tokens, cfg.memory_max_tokens, cfg.memory_max_eur,
                                      cfg.memory_max_eur), demo=is_demo(self.engine, campaign_ref)).open_turn()
        try:
            intro, bridges = await asyncio.wait_for(
                journal_book.linking_texts(self.llm, chapters, budget, lang=lang), LINKING_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - le livre sort sans liaisons plutôt que pas du tout
            log_event("journal.linking", ok=False, version=version, reason=getattr(exc, "reason", None) or type(exc).__name__)
            return None, {}
        with Session(self.engine) as db:
            if db.get(JournalTexts, key) is None:
                db.add(JournalTexts(key=key, campaign_ref=campaign_ref, intro=intro, bridges=bridges))
                db.commit()
        log_event("journal.linking", ok=True, version=version, chapters=len(chapters), tokens=budget.tokens)
        return intro, bridges

    async def texts(self, campaign_ref: str, *, version: str, lang: str, chapters: list[dict[str, Any]],
                    npcs: list[dict[str, str]], places: list[dict[str, str]]) -> dict[str, Any]:
        """`chapters` : `{session_ref, title, summary}` du hub, dans l'ordre ; `summary` (et `npcs`, `places`) en
        version MJ seulement, la route le garantit."""
        if version == "players":
            material = self.players_material(campaign_ref, [c["session_ref"].removeprefix("session/") for c in chapters])
            texts = {c["session_ref"]: material["texts"].get(c["session_ref"].removeprefix("session/")) for c in chapters}
            npcs, places = material["npcs"], material["places"]
        else:
            texts = {c["session_ref"]: c.get("summary") or None for c in chapters}
        written = [{"handle": f"c{i}", "title": c["title"], "text": texts[c["session_ref"]]}
                   for i, c in enumerate(chapters) if texts[c["session_ref"]]]
        intro, bridges = await self.linking(campaign_ref, version, lang, written)
        out = [{"session_ref": c["session_ref"], "text": texts[c["session_ref"]] if version == "players" else None,
                "bridge": bridges.get(f"c{i}")} for i, c in enumerate(chapters)]
        return {"version": version, "lang": lang, "intro": intro, "chapters": out,
                "npcs": npcs if version == "players" else [], "places": places if version == "players" else []}
