"""Cycle de vie d'un brouillon d'univers : création (tâche de fond), relecture/édition, publication au nom de l'humain."""
from __future__ import annotations

import asyncio
import hashlib
from datetime import timedelta
from typing import Any

from sqlalchemy import func
from sqlmodel import Session, select

from rpg_gm_agents.agents.architect import SIZES, WorldDraft, generate_draft, to_entities, validate_draft
from rpg_gm_agents.config import Limits
from rpg_gm_agents.db import GenerationJob, utcnow
from rpg_gm_agents.errors import BudgetExceeded, Conflict, Forbidden, GMError, NotFound, UpstreamUnavailable, ValidationFailed
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.logging_utils import log_event
from rpg_gm_agents.mcp_clients.registry import ENGINE, CallContext

ERROR_STATUS = {"forbidden": 403, "not_found": 404, "validation_error": 422, "conflict": 409}


class ArchitectService:
    def __init__(self, services) -> None:
        self.s = services
        self._tasks: set[asyncio.Task] = set()

    # ---------- lecture ----------
    def load(self, job_id: str, sub: str) -> GenerationJob:
        """Un brouillon n'est lisible que par son créateur ; un autre utilisateur obtient 404."""
        with Session(self.s.engine) as db:
            job = db.get(GenerationJob, job_id)
            if job is None or job.created_by != sub:
                raise NotFound("Not found")
            db.expunge(job)
            return job

    @staticmethod
    def view(job: GenerationJob) -> dict[str, Any]:
        return {"job_id": job.id, "status": job.status, "campaign_ref": job.campaign_ref, "universe_ref": job.universe_ref,
                "edition_id": job.edition_id, "lang": job.lang, "draft": job.draft or None, "warnings": job.warnings,
                "published": job.published, "error_code": job.error_code,
                "usage": {"tokens": job.tokens, "eur": round(job.eur, 6)}, "created_at": job.created_at.isoformat()}

    # ---------- création ----------
    def start(self, *, sub: str, campaign_ref: str, universe_ref: str, edition_id: str, lang: str, size: str,
              instruction: str) -> GenerationJob:
        if size not in SIZES:
            raise ValidationFailed("Unknown size")
        cfg = self.s.settings
        with Session(self.s.engine) as db:
            running = db.exec(select(func.count()).select_from(GenerationJob).where(
                GenerationJob.created_by == sub, GenerationJob.status == "running")).one()
            today = db.exec(select(func.count()).select_from(GenerationJob).where(
                GenerationJob.campaign_ref == campaign_ref,
                GenerationJob.created_at >= utcnow() - timedelta(days=1))).one()
            if running >= cfg.architect_max_running_per_user or today >= cfg.architect_max_per_day_per_campaign:
                raise BudgetExceeded("Too many generations", reason="too_many_generations")
            job = GenerationJob(created_by=sub, campaign_ref=campaign_ref, universe_ref=universe_ref, edition_id=edition_id,
                                lang=lang, instruction_hash=hashlib.sha256(instruction.encode()).hexdigest())
            db.add(job)
            db.commit()
            db.refresh(job)
            db.expunge(job)
        task = asyncio.create_task(self._generate(job.id, instruction, size))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job

    async def drain(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def shutdown(self, timeout: float = 10.0) -> None:
        try:
            await asyncio.wait_for(self.drain(), timeout)
        except asyncio.TimeoutError:
            for t in list(self._tasks):
                t.cancel()

    def _ctx(self, job: GenerationJob) -> CallContext:
        return CallContext(view="gm", session_id=f"gen-{job.id}", turn_id=job.id, campaign_ref=job.campaign_ref,
                           universe_ref=job.universe_ref, edition_id=job.edition_id, lang=job.lang)

    async def _generate(self, job_id: str, instruction: str, size: str) -> None:
        cfg = self.s.settings
        status, error, draft, warnings = "failed", None, {}, []
        budget = SessionBudget(Limits(cfg.architect_max_tokens, cfg.architect_max_tokens, cfg.architect_max_eur,
                                      cfg.architect_max_eur)).open_turn()
        try:
            with Session(self.s.engine) as db:
                job = db.get(GenerationJob, job_id)
                db.expunge(job)
            raw = await generate_draft(self.s.llm, instruction, lang=job.lang, size=size, edition=job.edition_id,
                                       budget=budget, max_tokens=min(8000, cfg.architect_max_tokens // 2))
            draft, warnings = await validate_draft(raw, lang=job.lang, size=size, edition=job.edition_id,
                                                   registry=self.s.registry, ctx=self._ctx(job))
            status = "ready"
        except GMError as e:
            error = e.reason or e.code
        except asyncio.CancelledError:
            error = "cancelled"
            raise
        except Exception as exc:  # noqa: BLE001
            error = "internal_error"
            log_event("architect.failed", error_type=type(exc).__name__)
        finally:
            try:
                with Session(self.s.engine) as db:
                    job = db.get(GenerationJob, job_id)
                    job.status, job.draft, job.warnings, job.error_code = status, draft, warnings, error
                    job.tokens, job.eur = budget.tokens, budget.eur
                    db.add(job)
                    db.commit()
            except Exception as exc:  # noqa: BLE001
                log_event("architect.finalize_failed", error_type=type(exc).__name__)

    # ---------- relecture : édition humaine du brouillon ----------
    async def replace_draft(self, job_id: str, sub: str, raw: WorldDraft, size: str) -> GenerationJob:
        job = self.load(job_id, sub)
        if job.status != "ready":
            raise Conflict("Only a ready draft can be edited", reason="draft_not_editable")
        draft, warnings = await validate_draft(raw, lang=job.lang, size=size, edition=job.edition_id,
                                               registry=self.s.registry, ctx=self._ctx(job))
        with Session(self.s.engine) as db:
            row = db.get(GenerationJob, job_id)
            row.draft, row.warnings = draft, warnings
            db.add(row)
            db.commit()
            db.refresh(row)
            db.expunge(row)
        return row

    # ---------- publication (action humaine, au nom de l'utilisateur) ----------
    async def publish(self, job_id: str, sub: str, codex_token: str) -> dict[str, Any]:
        job = self.load(job_id, sub)
        if job.status not in ("ready",):
            raise Conflict("Only a ready draft can be published", reason="draft_not_publishable")
        entities = to_entities(job.draft, job.universe_ref, job.edition_id)
        ctx = self._ctx(job)
        ctx.user_tokens = {"rpg-codex": codex_token}
        created = dict(job.published)
        failure: dict[str, Any] | None = None
        for local_id, payload in entities:
            if local_id in created:
                continue  # reprise après échec partiel : jamais de doublon
            try:
                res = await self.s.registry.call(ENGINE, "create_entity", {"body": payload}, ctx)
            except GMError as e:
                failure = {"id": local_id, "code": e.reason or e.code}
                break
            if not res.ok:
                if res.error_code == "tool_unavailable":  # le serveur codex ne publie pas (encore) create_entity
                    raise UpstreamUnavailable("Publication is not available yet", reason="publish_unavailable")
                failure = {"id": local_id, "code": res.error_code or "rejected"}
                break
            created[local_id] = str(res.data.get("id") or local_id)
            self._save_progress(job_id, created)
        with Session(self.s.engine) as db:
            row = db.get(GenerationJob, job_id)
            row.published = created
            if failure is None:
                row.status = "published"
            db.add(row)
            db.commit()
        if failure is not None:
            raise Conflict("Publication interrupted; retry to resume", reason=f"publish_failed:{failure['code']}"[:60])
        return {"job_id": job_id, "status": "published", "created": created}

    def _save_progress(self, job_id: str, created: dict[str, str]) -> None:
        with Session(self.s.engine) as db:
            row = db.get(GenerationJob, job_id)
            row.published = dict(created)
            db.add(row)
            db.commit()
