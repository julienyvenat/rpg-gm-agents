"""Cycle de vie d'un brouillon d'univers : création (tâche de fond), relecture/édition, publication au nom de l'humain."""
from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import func, update
from sqlmodel import Session, select

from rpg_gm_agents.agents.director import clean_prompt
from rpg_gm_agents.agents.architect import SIZES, WorldDraft, generate_draft, to_entities, validate_draft
from rpg_gm_agents.config import Limits
from rpg_gm_agents.db import GenerationJob, utcnow
from rpg_gm_agents.errors import BudgetExceeded, Conflict, Forbidden, GMError, NotFound, UpstreamUnavailable, ValidationFailed
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.logging_utils import log_event
from rpg_gm_agents.mcp_clients.backend import ToolResult
from rpg_gm_agents.mcp_clients.registry import ENGINE, CallContext
from rpg_gm_agents.refs import normalize_universe_ref

MAX_DRAFT_BYTES = 120_000
PORTRAIT_SIZE = (1024, 1024)  # format « portrait » de rpg-media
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

    def view(self, job: GenerationJob) -> dict[str, Any]:
        return {"job_id": job.id, "status": job.status, "campaign_ref": job.campaign_ref, "universe_ref": job.universe_ref,
                "edition_id": job.edition_id, "lang": job.lang, "draft": job.draft or None, "draft_hash": self.draft_hash(job.draft) if job.draft else None,
                "warnings": job.warnings,
                "published": job.published, "error_code": job.error_code,
                "usage": {"tokens": job.tokens, "eur": round(job.eur, 6)}, "created_at": job.created_at.isoformat()}

    # ---------- création ----------
    def start(self, *, sub: str, campaign_ref: str, universe_ref: str, edition_id: str, lang: str, size: str,
              instruction: str) -> GenerationJob:
        if size not in SIZES:
            raise ValidationFailed("Unknown size")
        try:
            universe_ref = normalize_universe_ref(universe_ref)
        except ValueError as exc:
            raise ValidationFailed(str(exc)) from None
        cfg = self.s.settings
        with Session(self.s.engine) as db:
            running = db.exec(select(func.count()).select_from(GenerationJob).where(
                GenerationJob.created_by == sub, GenerationJob.status == "running")).one()
            today = db.exec(select(func.count()).select_from(GenerationJob).where(
                GenerationJob.campaign_ref == campaign_ref,
                GenerationJob.created_at >= utcnow() - timedelta(days=1))).one()
            per_user = db.exec(select(func.count()).select_from(GenerationJob).where(
                GenerationJob.created_by == sub, GenerationJob.created_at >= utcnow() - timedelta(days=1))).one()
            if (running >= cfg.architect_max_running_per_user or today >= cfg.architect_max_per_day_per_campaign
                    or per_user >= cfg.architect_max_per_day_per_user):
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
            await asyncio.sleep(0)  # Python 3.13 : un gather de tâches finies ne cède pas la main ; laisse tourner les rappels de fin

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
    @staticmethod
    def draft_hash(draft: dict[str, Any]) -> str:
        """Empreinte du brouillon relu : la publication n'est valable que pour CE contenu."""
        return hashlib.sha256(json.dumps(draft, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]

    async def replace_draft(self, job_id: str, sub: str, raw: WorldDraft, size: str) -> GenerationJob:
        job = self.load(job_id, sub)
        if job.status != "ready" or job.published:
            raise Conflict("The draft is locked", reason="draft_locked")  # publication entamée : plus d'édition
        cfg = self.s.settings
        if job.edits >= cfg.architect_max_edits:
            raise BudgetExceeded("Too many edits", reason="too_many_edits")
        encoded = raw.model_dump_json()
        if len(encoded) > MAX_DRAFT_BYTES or len(raw.npcs) > 2 * SIZES[size]["npcs"] + 5 or len(raw.locations) > 2 * SIZES[size]["locations"] + 5:
            raise ValidationFailed("The draft is too large", reason="draft_too_large")
        draft, warnings = await validate_draft(raw, lang=job.lang, size=size, edition=job.edition_id,
                                               registry=self.s.registry, ctx=self._ctx(job))
        with Session(self.s.engine) as db:
            row = db.get(GenerationJob, job_id)
            if row.status != "ready" or row.published:
                raise Conflict("The draft is locked", reason="draft_locked")
            row.draft, row.warnings, row.edits = draft, warnings, row.edits + 1
            db.add(row)
            db.commit()
            db.refresh(row)
            db.expunge(row)
        return row

    # ---------- publication (action humaine, au nom de l'utilisateur) ----------
    def _claim(self, job_id: str, draft_hash: str) -> GenerationJob:
        """Transition atomique ready → publishing liée à l'empreinte relue : deux publications simultanées ne coexistent pas."""
        with Session(self.s.engine) as db:
            row = db.get(GenerationJob, job_id)
            if row is None or row.status != "ready":
                raise Conflict("Only a ready draft can be published", reason="draft_not_publishable")
            if self.draft_hash(row.draft) != draft_hash:
                raise Conflict("The draft changed since it was reviewed", reason="draft_changed")
            res = db.execute(update(GenerationJob).where(GenerationJob.id == job_id, GenerationJob.status == "ready")
                             .values(status="publishing"))
            db.commit()
            if res.rowcount != 1:
                raise Conflict("A publication is already running", reason="publish_in_progress")
            db.refresh(row)
            db.expunge(row)
            return row

    async def publish(self, job_id: str, sub: str, codex_token: str, draft_hash: str) -> dict[str, Any]:
        self.load(job_id, sub)
        job = self._claim(job_id, draft_hash)
        ctx = self._ctx(job)
        ctx.user_tokens = {"rpg-codex": codex_token}
        created = dict(job.published)
        failure: dict[str, Any] | None = None
        unavailable = False
        try:
            suffix = job.id.replace("-", "")[:6]
            sc = job.draft.get("scenario") or {}
            sid = f"scenario/{sc['key']}-{suffix}" if sc else None
            entities, patches = to_entities(job.draft, job.universe_ref, job.edition_id, suffix)
            for local_id, payload in entities:
                if local_id in created:
                    continue  # reprise après échec partiel : jamais de doublon
                if local_id == sid and sc.get("pregens"):
                    # portraits juste avant le scénario qui les porte : une publication refusée plus tôt ne facture aucune image ;
                    # résultats gardés dans la progression (`portrait:<clé>`), jamais redemandés à la reprise
                    await self._portraits(job_id, sc["pregens"], ctx, created)
                    portraits = {k.split(":", 1)[1]: v for k, v in created.items() if k.startswith("portrait:") and v}
                    payload = dict(to_entities(job.draft, job.universe_ref, job.edition_id, suffix, portraits)[0])[sid]
                res = await self.s.registry.call(ENGINE, "create_entity", {"entity": payload}, ctx)
                if not res.ok and res.error_code == "conflict":
                    # ids propres à ce job : un conflit ne peut venir que d'une création précédente dont l'accusé s'est perdu
                    res = ToolResult(True, {"id": local_id, "revision": 1})
                if not res.ok:
                    if res.error_code == "tool_unavailable":
                        unavailable = True
                    failure = {"id": local_id, "code": res.error_code or "rejected"}
                    break
                created[local_id] = str(res.data.get("revision") or 1)  # révision courante (pour les mises à jour)
                self._save_progress(job_id, created)
            if failure is None:  # liens entre scènes, posés quand toutes les scènes existent
                payloads = dict(entities)
                for scene_id, data in patches:
                    if f"patch:{scene_id}" in created:
                        continue
                    patch = {"expected_revision": int(created.get(scene_id, "1")), "data": data}
                    res = await self.s.registry.call(ENGINE, "update_entity", {"entity_id": scene_id, "patch": patch}, ctx)
                    if not res.ok and res.error_code in ("conflict", "version_conflict"):
                        res = ToolResult(True, {})  # révision déjà avancée : le lien a été posé (accusé perdu à l'essai précédent)
                    if not res.ok:
                        failure = {"id": scene_id, "code": res.error_code or "rejected"}
                        unavailable = res.error_code == "tool_unavailable"
                        break
                    created[f"patch:{scene_id}"] = "1"
                    self._save_progress(job_id, created)
        except GMError as e:
            failure = {"id": "", "code": e.reason or e.code}
        except BaseException as exc:  # annulation (client parti, arrêt) ou erreur imprévue : jamais « published », reprise possible
            failure = {"id": "", "code": "interrupted"}
            log_event("architect.publish_interrupted", error_type=type(exc).__name__[:40])
            raise
        finally:
            with Session(self.s.engine) as db:
                row = db.get(GenerationJob, job_id)
                row.published = created
                row.status = "published" if failure is None else "ready"  # échec : retour à `ready`, reprise possible
                db.add(row)
                db.commit()
        if unavailable:
            raise UpstreamUnavailable("Publication is not available yet", reason="publish_unavailable")
        if failure is not None:
            raise Conflict("Publication interrupted; retry to resume", reason=f"publish_failed:{failure['code']}"[:60])
        return {"job_id": job_id, "status": "published", "created": [k for k in created if not k.startswith(("patch:", "portrait:"))],
                "portraits": {k.split(":", 1)[1]: v or None for k, v in created.items() if k.startswith("portrait:")}}

    async def _portraits(self, job_id: str, pregens: list[dict[str, Any]], ctx: CallContext, created: dict[str, str]) -> None:
        """Un portrait rpg-media (`generate_image`, type portrait) par prêt-à-jouer, attendu de façon BORNÉE (un `get_job` par
        délai de `architect_portrait_delays`, `architect_portrait_timeout` au total). Résultat noté dans `created` sous
        `portrait:<clé>` (asset `media:asset/<uuid>`, ou vide si échec ou délai dépassé : jamais redemandé à la reprise).
        Aucune erreur ne remonte : un portrait manquant ne bloque jamais la publication."""
        cfg = self.s.settings
        todo = [p for p in pregens if f"portrait:{p['key']}" not in created]
        if not todo or not cfg.architect_portrait_delays:
            return
        pending: dict[str, str] = {}

        async def call(tool: str, args: dict[str, Any]) -> ToolResult | None:
            try:
                return await self.s.registry.call(ENGINE, tool, args, ctx)
            except GMError:
                return None

        def settle(key: str, data: dict[str, Any] | None) -> bool:
            status = (data or {}).get("status")
            if status not in ("done", "failed"):
                return False
            ids = [a for a in data.get("asset_ids") or [] if isinstance(a, str)] if status == "done" else []
            try:
                created[f"portrait:{key}"] = "media:asset/" + str(uuid.UUID(ids[0].removeprefix("asset/"))) if ids else ""
            except ValueError:
                created[f"portrait:{key}"] = ""
            pending.pop(key, None)
            return True

        async def run() -> None:
            for p in todo:
                name = p["name"].get("en") or p["name"].get("fr") or ""
                prompt = clean_prompt(p.get("portrait_prompt") or f"Portrait of {name}, a fantasy "
                                      f"{p['species_ref'].split('/')[-1]} {p['class_ref'].split('/')[-1]}, bust, painterly")
                body = {"image": {"type": "portrait", "prompt": prompt or "Portrait of a fantasy adventurer, bust, painterly",
                                  "width": PORTRAIT_SIZE[0], "height": PORTRAIT_SIZE[1], "lang": "en"},
                        "provider": cfg.media_image_provider, "campaign_ref": ctx.campaign_ref, "universe_ref": ctx.universe_ref}
                res = await call("generate_image", {"body": body})
                ident = (res.data.get("id") or res.data.get("job_id")) if res is not None and res.ok else None
                if not settle(p["key"], res.data if res is not None and res.ok else None):
                    if isinstance(ident, str) and ident:
                        pending[p["key"]] = ident
                    else:
                        created[f"portrait:{p['key']}"] = ""
            for delay in cfg.architect_portrait_delays:
                if not pending:
                    return
                await asyncio.sleep(delay)
                for key, ident in list(pending.items()):
                    res = await call("get_job", {"ident": ident.removeprefix("job/")})  # media : UUID nu
                    if res is not None and not res.ok and res.error_code == "not_found":
                        settle(key, {"status": "failed"})
                    elif res is not None and res.ok:
                        settle(key, res.data)

        try:
            await asyncio.wait_for(run(), cfg.architect_portrait_timeout)
        except asyncio.TimeoutError:
            pass
        except Exception as exc:  # noqa: BLE001 - un portrait ne fait jamais échouer la publication
            log_event("architect.portrait_failed", error_type=type(exc).__name__)
        if pending:  # jobs encore en file chez rpg-media : abandonnés (ids journalisés pour le suivi des coûts)
            log_event("architect.portrait_abandoned", code="portrait_timeout", job_ids=sorted(pending.values())[:10])
        for p in todo:
            if f"portrait:{p['key']}" not in created:
                created[f"portrait:{p['key']}"] = ""  # attente épuisée : sans portrait
        self._save_progress(job_id, created)

    def _save_progress(self, job_id: str, created: dict[str, str]) -> None:
        with Session(self.s.engine) as db:
            row = db.get(GenerationJob, job_id)
            row.published = dict(created)
            db.add(row)
            db.commit()
