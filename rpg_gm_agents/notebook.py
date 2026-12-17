"""Écriture des entrées automatiques du carnet du joueur (CDC « Carnet du joueur », lot 2 : CJ-2, CJ-3, CJ-9).

À chaque lot relevé par l'IA de mémoire de campagne, ce module relit la partie publique du lot (ce que les joueurs ont vu
ou entendu) et écrit dans le carnet de chaque personnage **présent** (participants de la séance du hub) les PNJ
rencontrés, lieux visités, quêtes et pistes, objets importants, avec seulement ce que le personnage sait. Un absent ne
reçoit rien. Écriture : outil `record_notebook_entry` de rpg-characters (contrat du lot 0, `docs/notebook.md`),
idempotent par personnage, campagne et `codex_ref`.

Ce que le personnage sait : la transcription publique (jamais les messages `gm`) et la projection joueur du codex
(`GM_AGENTS_CODEX_PLAYER_VIEW=projection` ; sans elle, aucune fiche du codex n'est lue, jamais la vue MJ). Un appel
seulement quand l'entrée change (`NotebookAutoEntry`) : recroiser un PNJ ne crée pas de doublon.

Robustesse : un échec (modèle, budget, service) n'arrête jamais le relevé de la mémoire ; le lot suivant reprend.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field, replace
from typing import Any

from sqlmodel import Session, col, select

from rpg_gm_agents.agents import notebook_keeper
from rpg_gm_agents.agents.memory_keeper import Planned
from rpg_gm_agents.config import Limits
from rpg_gm_agents.db import GameSession, NotebookAutoEntry, utcnow
from rpg_gm_agents.demo import is_demo
from rpg_gm_agents.errors import GMError
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.logging_utils import log_event
from rpg_gm_agents.mcp_clients.registry import ENGINE, CallContext

CHARACTER_PREFIX = "characters:character/"


@dataclass
class NotebookPass:
    """Un passage de la mémoire : personnages présents et entités révélées, lus une fois."""
    ctx: CallContext  # vue MJ du service, PJ présents seulement (`character_ids`)
    session_id: str
    present: list[str]
    revealed: list[notebook_keeper.Revealed]
    budget: SessionBudget
    counts: dict[str, int] = field(default_factory=dict)
    spent: list[Any] = field(default_factory=list)  # budgets de tour ouverts, pour le suivi des dépenses


class NotebookWriter:
    def __init__(self, *, engine, settings, llm, registry) -> None:
        self.engine, self.settings, self.llm, self.registry = engine, settings, llm, registry

    async def present(self, ctx: CallContext, session_id: str, hub_id: str) -> list[str]:
        """Personnages des joueurs participant à la séance du hub (UUID nus), dans l'ordre du hub.

        Séance close, le hub ne donne plus de participants : la passe finale reprend les PJ de la séance du MJ IA,
        que la table tient à jour à chaque arrivée ou départ (présents au dernier changement)."""
        res = await self.registry.call(ENGINE, "get_session_context", {"ident": hub_id}, ctx)
        data = res.data if res.ok and isinstance(res.data, dict) else {}
        rows = data.get("participants")
        session = data.get("session")
        if not rows and isinstance(session, dict) and session.get("state") == "closed":
            with Session(self.engine) as db:
                game = db.get(GameSession, session_id)
            rows = [{"role": "player", "character_ref": CHARACTER_PREFIX + str(c)}
                    for c in (game.character_ids if game is not None else [])]
        out: list[str] = []
        for row in rows if isinstance(rows, list) else []:
            ref = row.get("character_ref") if isinstance(row, dict) and row.get("role") == "player" else None
            if isinstance(ref, str) and ref.startswith(CHARACTER_PREFIX):
                ident = ref.removeprefix(CHARACTER_PREFIX)
                try:
                    uuid.UUID(ident)
                except ValueError:
                    continue
                if ident not in out:
                    out.append(ident)
        return out

    async def revealed(self, ctx: CallContext, planned: Planned) -> list[notebook_keeper.Revealed]:
        """PNJ et lieux du scénario révélés dans la campagne : projection joueur seulement, jamais la vue MJ."""
        if not self.registry.codex_player_projection:
            return []
        player = replace(ctx, view="player", character_ids=None, turn_id=f"notebook-{uuid.uuid4()}")
        out = []
        for kind, tool, arg, items in (("npc", "get_npc", "npc_id", planned.npcs),
                                       ("place", "get_location", "location_id", planned.places)):
            for item in items:
                res = await self.registry.call(ENGINE, tool, {arg: item["id"]}, player)
                data = res.data if res.ok and isinstance(res.data, dict) else None
                if data is not None and tool == "get_location":
                    data = data.get("location") if isinstance(data.get("location"), dict) else None
                if data is not None and data.get("id") == item["id"]:  # non révélé : not_found, rien
                    out.append(notebook_keeper.revealed_from(f"codex:{item['id']}", kind, data))
        return out

    async def start(self, ctx: CallContext, session_id: str, hub_id: str, planned: Planned) -> NotebookPass | None:
        """Prépare le passage ; None quand personne n'est présent ou que le hub ne répond pas (rien à écrire)."""
        try:
            present = await self.present(ctx, session_id, hub_id)
            if not present:
                return None
            revealed = await self.revealed(ctx, planned)
        except GMError as exc:
            log_event("notebook.pass", reason="start_failed", session_id=session_id, code=exc.reason or exc.code)
            return None
        cfg = self.settings
        budget = SessionBudget(Limits(cfg.memory_max_tokens, cfg.memory_max_tokens, cfg.memory_max_eur, cfg.memory_max_eur),
                               demo=is_demo(self.engine, ctx.campaign_ref))
        return NotebookPass(ctx=replace(ctx, character_ids=frozenset(present)), session_id=session_id, present=present,
                            revealed=revealed, budget=budget)

    def known(self, campaign_ref: str, characters: list[str]) -> list[dict[str, str]]:
        """Entrées déjà écrites pour ces personnages (la plus récente par référence), pour reprendre la même entrée."""
        with Session(self.engine) as db:
            rows = db.exec(select(NotebookAutoEntry).where(NotebookAutoEntry.campaign_ref == campaign_ref,
                                                           col(NotebookAutoEntry.character_id).in_(characters))
                           .order_by(col(NotebookAutoEntry.updated_at).desc())).all()
        out: dict[str, dict[str, str]] = {}
        for row in rows:
            out.setdefault(row.codex_ref, {"kind": row.kind, "codex_ref": row.codex_ref, "title": row.title,
                                           "content": row.content})
        return list(out.values())

    async def write(self, run: NotebookPass, public_lines: list[str], *, lang: str) -> None:
        """Relève un lot (partie publique seulement) et écrit ce qui a changé chez chaque personnage présent."""
        if not public_lines:
            return
        campaign = run.ctx.campaign_ref or ""
        try:
            known = self.known(campaign, run.present)
            turn = run.budget.open_turn()
            run.spent.append(turn)
            observations = await notebook_keeper.observe(self.llm, public_lines, run.revealed, known, turn, lang=lang,
                                                         max_tokens=min(2000, self.settings.memory_max_tokens // 4))
            for body in notebook_keeper.entries(observations, run.revealed, known):
                for character in run.present:
                    await self._record(run, campaign, character, body)
        except GMError as exc:
            log_event("notebook.pass", reason="failed", session_id=run.session_id, code=exc.reason or exc.code)
            run.counts["failed"] = run.counts.get("failed", 0) + 1

    async def _record(self, run: NotebookPass, campaign: str, character: str, body: dict[str, str]) -> None:
        with Session(self.engine) as db:
            row = db.exec(select(NotebookAutoEntry).where(NotebookAutoEntry.campaign_ref == campaign,
                                                          NotebookAutoEntry.character_id == character,
                                                          NotebookAutoEntry.codex_ref == body["codex_ref"])).first()
        if row is not None and (row.kind, row.title, row.content) == (body["kind"], body["title"], body["content"]):
            return  # rien de nouveau : pas d'appel (une entrée supprimée par le joueur ne revient pas à chaque lot)
        res = await self.registry.call(ENGINE, "record_notebook_entry", {"ident": character, **body}, run.ctx)
        if not res.ok:  # service injoignable : GMError, levée par le registre ; ici un refus (personnage parti…)
            run.counts["rejected"] = run.counts.get("rejected", 0) + 1  # les autres personnages continuent
            log_event("notebook.pass", reason="rejected", session_id=run.session_id, code=res.error_code)
            return
        with Session(self.engine) as db:
            row = db.exec(select(NotebookAutoEntry).where(NotebookAutoEntry.campaign_ref == campaign,
                                                          NotebookAutoEntry.character_id == character,
                                                          NotebookAutoEntry.codex_ref == body["codex_ref"])).first()
            row = row or NotebookAutoEntry(campaign_ref=campaign, character_id=character, codex_ref=body["codex_ref"],
                                           kind=body["kind"], title=body["title"])
            row.kind, row.title, row.content, row.updated_at = body["kind"], body["title"], body["content"], utcnow()
            db.add(row)
            db.commit()
        run.counts["written"] = run.counts.get("written", 0) + 1
