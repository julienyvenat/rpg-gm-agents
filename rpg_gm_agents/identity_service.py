"""Architecte d'univers : file des tâches d'identité du codex (CDC « Identité visuelle et sonore des PNJ », lot 3).

Créer un PNJ met en file, dans le codex, son portrait et sa voix ; confirmer une voix y met ses répliques fétiches ;
relancer un volet depuis le Studio le remet en file (cri d'un type de créature compris). Ce service vide cette file,
sans action du créateur (ID-3) :

- `npc_portrait` / `npc_voice` : le modèle rédige description et prompt (ou description de voix et extrait), rpg-media
  produit plusieurs candidats (un job par seed), puis `propose_npc_identity` les soumet au créateur ;
- `creature_cry` : recherche d'un cri dans les banques de sons de media (source et licence conservées) ;
- `npc_lines` : le modèle écrit les répliques fétiches manquantes, chacune est enregistrée par clonage de la voix
  confirmée (celle du PNJ, sinon celle de son type de créature), puis `set_npc_lines` ;
- `location_image` (liste de tâches de l'univers, CDC « Créer un univers par chat », lot 4) : le modèle décrit le lieu,
  rpg-media génère une image au format scène ; la tâche est prête avec la référence de l'image et sa description ;
- `random_tables` (CDC « Tables aléatoires », lot 1) : le modèle propose les tables de l'univers à partir de son lore,
  enregistrées dans le codex au statut « proposée » (`store_proposed_random_tables`), sans job de media ;
- `art_direction` (CDC « Direction artistique par univers », lot 2) : le modèle propose la fiche de l'univers
  (`propose_art_direction`, jamais par-dessus une fiche modifiée par le créateur), puis media génère la planche de
  référence (un PNJ, un lieu, un objet, un extrait de musique), rapportée dans le résultat de la tâche. Jamais bloquante :
  sans le PC de calcul, la planche est prête sans musique.

Rien n'est confirmé ici : seul le créateur humain confirme, dans le Studio. Les jobs de media tournent entre deux
passages ; le travail en cours est gardé en mémoire et suivi à chaque passage (`--watch`, ou `--until-done` pour un
lot nocturne, ID-9). Un serveur GPU arrêté (conception de voix impossible, clonage retombé sur une voix générique) laisse
la tâche en file, sans nouvel appel au modèle, jusqu'à son retour. Jamais pendant un tour de jeu.
"""
from __future__ import annotations

import asyncio
import dataclasses
import uuid
from itertools import zip_longest
from dataclasses import dataclass, field
from typing import Any

from rpg_gm_agents.agents import art_direction as art
from rpg_gm_agents.agents import identity as agent
from rpg_gm_agents.agents import random_tables
from rpg_gm_agents.agents.prepared_media import TRANSIENT, license_from, safe_code, uuid_of
from rpg_gm_agents.config import Limits
from rpg_gm_agents.errors import BudgetExceeded, GMError
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.logging_utils import in_action, log_event
from rpg_gm_agents.mcp_clients.registry import ENGINE, CallContext

KINDS = ("npc_portrait", "npc_voice", "creature_cry", "npc_lines", "location_image", "random_tables", "art_direction")
# Codes qui attendent le retour d'un fournisseur (GPU local arrêté…) : la tâche reste en file, ses jobs repartiront.
WAITING = TRANSIENT | {"provider_unavailable", "voice_fallback", "daily_quota_exhausted"}
MAX_TASKS_PER_RUN = 50
TOOLS = {"npc_portrait": "prepare_image", "npc_voice": "prepare_speech", "npc_lines": "prepare_speech",
         "creature_cry": "prepare_sound", "location_image": "prepare_image", "random_tables": None,
         "art_direction": "prepare_image"}  # planche : chaque job porte son outil (image ou musique)


@dataclass
class Job:
    body: dict[str, Any]
    meta: dict[str, Any]
    ident: str | None = None  # job/<uuid> une fois soumis
    view: dict[str, Any] | None = None  # job terminé (`done`)
    error: str | None = None  # échec définitif de ce candidat


@dataclass
class Work:
    """Tâche en cours pour une révision de la file : ce que le modèle a écrit et les jobs de media qui en découlent."""
    revision: int
    jobs: list[Job]
    data: dict[str, Any] = field(default_factory=dict)


class IdentityService:
    def __init__(self, services) -> None:
        self.s = services
        self.work: dict[tuple[str, str, str], Work] = {}

    def _ctx(self, run_id: str, lang: str) -> CallContext:
        return CallContext(view="gm", session_id=f"identity-{run_id}", turn_id=run_id, lang=lang)

    async def _call(self, ctx: CallContext, tool: str, args: dict[str, Any]) -> Any:
        res = await self.s.registry.call(ENGINE, tool, args, ctx)
        if not res.ok:
            raise GMError(f"{tool} failed", reason=safe_code(res.error_code))
        return res.data

    async def queue(self, ctx: CallContext, limit: int, universe: str | None) -> list[dict[str, Any]]:
        """Tâches en file, types alternés : une longue file de portraits n'affame pas les cris ni les répliques. Le travail
        en mémoire d'une tâche sortie de la file (élément supprimé…) est oublié."""
        lists = []
        for kind in KINDS:
            data = await self._call(ctx, "get_task_queue", {"kind": kind, "limit": MAX_TASKS_PER_RUN})
            items = [item for item in (data or {}).get("items", []) if isinstance(item, dict)
                     and item.get("kind") == kind and item.get("universe_id") and item.get("target_id")]
            if len(items) < MAX_TASKS_PER_RUN:  # file complète pour ce type : ce qui n'y est plus est abandonné
                present = {(item["universe_id"], kind, item["target_id"]) for item in items}
                for key in [key for key in self.work if key[1] == kind and key not in present]:
                    self.work.pop(key)
            lists.append([item for item in items if universe is None or item["universe_id"] == universe])
        tasks = [item for group in zip_longest(*lists) for item in group if item is not None]
        return tasks[:limit]

    async def report(self, ctx, task: dict[str, Any], revision: int, status: str, *, result=None, code=None):
        report: dict[str, Any] = {"request_revision": revision, "status": status}
        if result is not None:
            report["result"] = result
        if code is not None:
            report["error_code"] = code
        await self._call(ctx, "report_universe_task", {"universe_id": task["universe_id"], "kind": task["kind"],
                                                       "target_id": task["target_id"], "report": report})

    async def material(self, ctx, task: dict[str, Any]) -> dict[str, Any]:
        return await self._call(ctx, "get_task_material", {"universe_id": task["universe_id"], "kind": task["kind"],
                                                           "target_id": task["target_id"]}) or {}

    # ---------- une tâche ----------
    async def handle(self, ctx: CallContext, task: dict[str, Any], budget) -> str:
        key = (task["universe_id"], task["kind"], task["target_id"])
        revision = int(task.get("revision") or 0)
        work = self.work.get(key)
        if work is None or work.revision != revision:
            self.work.pop(key, None)
            material = await self.material(ctx, task)
            try:
                planned = await self.plan(ctx, task, material, revision, budget)
            except BudgetExceeded:
                raise
            except GMError as exc:
                await self.report(ctx, task, revision, "error", code=safe_code(exc.reason or "generation_failed"))
                return "failed"
            if isinstance(planned, dict):  # rien à produire (PNJ muet…)
                await self.report(ctx, task, revision, "ready", result=planned)
                return "skipped"
            if task.get("reason") == "restyle":
                # Regénération après un changement de style (direction artistique, lot 4) : ses images partent en priorité
                # « background », après les autres et hors partie sur le PC de calcul (§7).
                for job in planned.jobs:
                    if (job.meta.get("tool") or planned.data.get("tool")) == "prepare_image":
                        job.body = {**job.body, "priority": "background"}
            work = self.work[key] = planned
            await self.report(ctx, task, revision, "in_progress")
        waiting = await self.advance(ctx, work)
        if waiting:
            # GPU local arrêté : la tâche repasse en fin de file sans être close ; ses jobs repartiront au prochain passage.
            await self.report(ctx, task, 0, "error", code=waiting)
            return "waiting"
        if any(job.view is None and job.error is None for job in work.jobs):
            return "in_progress"
        try:
            outcome = await self.finish(ctx, task, work)
        except GMError as exc:
            self.work.pop(key, None)
            await self.report(ctx, task, revision, "error", code=safe_code(exc.reason or "identity_failed"))
            return "failed"
        if outcome == "waiting":
            await self.report(ctx, task, 0, "error", code="voice_fallback")
            return "waiting"
        self.work.pop(key, None)
        return outcome

    async def advance(self, ctx: CallContext, work: Work) -> str | None:
        """Soumet ou relit chaque job. Rend le code d'attente si un fournisseur manque (les jobs touchés repartiront). Un job
        facultatif (musique de la planche) dont le fournisseur manque est abandonné : il n'arrête pas le reste."""
        waiting = None
        for job in work.jobs:
            if job.view is not None or job.error is not None:
                continue
            tool = job.meta.get("tool") or work.data["tool"]
            try:
                if job.ident is None:
                    view = await self._call(ctx, tool, {"body": job.body})
                    if not isinstance(view, dict) or not isinstance(view.get("id"), str):
                        raise GMError("Invalid media job", reason="media_invalid_response")
                    job.ident = view["id"]
                else:
                    view = await self._call(ctx, "get_prepared_job", {"ident": uuid_of(job.ident, "job/")})
            except GMError as exc:
                code = safe_code(exc.reason)
                if code in WAITING and not job.meta.get("optional"):
                    job.ident, waiting = None, waiting or code
                else:
                    job.error = code  # job refusé ou illisible (purgé…) : ce candidat est perdu
                continue
            if view.get("status") == "failed":
                code = safe_code(view.get("error_code"))
                if code in WAITING and not job.meta.get("optional"):
                    job.ident, waiting = None, waiting or code
                else:
                    job.error = code
            elif view.get("status") == "done":
                if view.get("asset_ids"):
                    job.view = view
                else:
                    job.error = "media_invalid_response"
        return waiting

    # ---------- ce que le modèle rédige ----------
    async def plan(self, ctx, task, material, revision, budget) -> Work | dict[str, Any]:
        kind, owner = task["kind"], task["target_id"]
        lang, cfg = ctx.lang, self.s.settings
        identity = material.get("identity") or {}
        universe_ref = "codex:" + task["universe_id"]
        tokens = min(2000, cfg.architect_max_tokens // 4)
        n = cfg.identity_candidates
        if kind == "npc_portrait":
            facet = identity.get("portrait") or {}
            design = await agent.design_portrait(self.s.llm, material, facet.get("description"), budget, lang=lang,
                                                 max_tokens=tokens)
            jobs = [Job(agent.portrait_request(design, universe_ref, cfg.identity_image_provider, seed, agent.subject_of(owner)),
                        {"seed": seed}) for seed in (agent.seed(owner, revision, i) for i in range(n))]
            return Work(revision, jobs, {"tool": TOOLS[kind], "design": design.model_dump(),
                                         "describe": not facet.get("description")})
        if kind == "npc_voice":
            if identity.get("speaks") is False:
                return {"skipped": "silent"}
            facet = identity.get("voice") or {}
            design = await agent.design_voice(self.s.llm, material, facet.get("description"), budget, lang=lang,
                                              max_tokens=tokens)
            jobs = [Job(agent.voice_request(design, lang, universe_ref, cfg.identity_speech_provider, seed),
                        {"seed": seed}) for seed in (agent.seed(owner, revision, i) for i in range(n))]
            return Work(revision, jobs, {"tool": TOOLS[kind], "design": design.model_dump(),
                                         "describe": not facet.get("description")})
        if kind == "creature_cry":
            facet = identity.get("cry") or {}
            name = agent.text_of((material.get("target") or {}).get("name"), lang)
            query = facet.get("description") or name or agent.creature_name(owner)
            qlang = lang if facet.get("description") or name else "en"
            body = agent.cry_request(query, qlang, universe_ref, cfg.preparer_sound_provider)
            return Work(revision, [Job(body, {"query": query, "lang": qlang})], {"tool": TOOLS[kind]})
        if kind == "npc_lines":
            if identity.get("speaks") is False:
                return {"skipped": "silent"}
            lines = {line["key"]: line for line in identity.get("lines") or [] if isinstance(line, dict)}
            missing = [key for key in agent.SIGNATURE_KEYS if key not in lines]
            written = await agent.write_lines(self.s.llm, material, missing, budget, lang=lang,
                                              max_tokens=tokens) if missing else {}
            new = {key: {"key": key, "text": {lang: text}} for key, text in written.items()}
            voice = (identity.get("effective") or {}).get("voice") or {}
            jobs = []
            if voice.get("asset_ref") and voice.get("transcript"):
                for line in [*lines.values(), *new.values()]:
                    text = agent.text_of(line.get("text"), lang)
                    if text and (not line.get("asset_ref") or line.get("voice_asset_ref") != voice["asset_ref"]):
                        body = agent.line_request(text, lang, voice, universe_ref, cfg.identity_speech_provider,
                                                  cfg.preparer_speech_format, line["key"])
                        jobs.append(Job(body, {"key": line["key"], "text": line["text"]}))
            return Work(revision, jobs, {"tool": TOOLS[kind], "new": new, "voice": voice.get("asset_ref")})
        if kind == "location_image":
            design = await agent.design_place(self.s.llm, material, budget, lang=lang, max_tokens=tokens)
            body = agent.place_request(design, universe_ref, cfg.identity_image_provider, agent.seed(owner, revision, 0),
                                       agent.subject_of(owner))
            return Work(revision, [Job(body, {})], {"tool": TOOLS[kind], "design": design.model_dump()})
        if kind == "random_tables":
            output = await random_tables.propose(self.s.llm, material, budget, lang=lang,
                                                 max_tokens=min(8000, cfg.architect_max_tokens // 2))
            rules_ctx = dataclasses.replace(ctx, edition_id=(material.get("universe") or {}).get("edition_id"))
            tables, dropped = await random_tables.to_codex(output, material, lang, self._monster_check(rules_ctx))
            if not tables:
                raise GMError("No valid table proposed", reason="no_valid_table")
            return Work(revision, [], {"tool": TOOLS[kind], "tables": tables, "dropped": dropped})
        if kind == "art_direction":
            return await self.plan_board(ctx, task, material, revision, budget)
        raise GMError("Unsupported task", reason="unsupported_task")

    async def plan_board(self, ctx, task, material, revision, budget) -> Work:
        """Propose la fiche si le créateur ne l'a pas modifiée (avant les jobs : media la lit à chaque image), puis prépare
        les jobs de la planche. Une proposition refusée (fiche modifiée entre-temps) laisse la planche se faire.
        Une fiche déjà proposée depuis la demande (passage précédent, autre processus) n'est pas reproposée : sa révision
        changerait, media referait les images et la planche ne finirait jamais. Dates ISO du codex, à la seconde."""
        cfg, universe = self.s.settings, task["universe_id"]
        current = material.get("art_direction") or {}
        updated, requested = current.get("updated_at"), (material.get("task") or {}).get("requested_at")
        propose = current.get("status") == "none" or current.get("status") == "proposed" and not (
            isinstance(updated, str) and isinstance(requested, str) and updated >= requested)
        output = await art.design(self.s.llm, material, propose=propose, budget=budget,
                                  max_tokens=min(4000, cfg.architect_max_tokens // 2))
        board, sound, sheet_revision = output, current.get("sound"), current.get("revision")
        if isinstance(output, art.ArtDirectionDesign):
            board = output.board
            proposal = art.to_codex(output, current, current.get("revision"))
            try:
                sheet = await self._call(ctx, "propose_art_direction", {"universe_id": universe, **proposal})
                sound, sheet_revision = (sheet or {}).get("sound"), (sheet or {}).get("revision")
            except GMError as exc:
                if exc.reason != "conflict":
                    raise
                sheet_revision = None  # le créateur vient de la modifier : le codex a remis la planche en file
        assert isinstance(board, art.BoardDesign)
        requests = art.board_requests(board, sound, "codex:" + universe, cfg.identity_image_provider,
                                      cfg.art_board_music_provider, universe, revision)
        jobs = [Job(body, {"item": item, "tool": tool, "optional": item == "music"}) for item, tool, body in requests]
        return Work(revision, jobs, {"tool": TOOLS["art_direction"], "board": board.model_dump(),
                                     "sheet_revision": sheet_revision})

    def _monster_check(self, ctx: CallContext):
        """Monstre du SRD confirmé par rpg-rules (slug exact), ou None : inconnu, ou rpg-rules indisponible."""
        seen: dict[str, str | None] = {}

        async def check(slug: str) -> str | None:
            if slug not in seen:
                res = await self.s.registry.call("architect", "get_entity", {"type": "monster", "slug_or_name": slug}, ctx)
                ident = (res.data.get("data") or {}).get("id") if res.ok and isinstance(res.data, dict) else None
                seen[slug] = ident.split("/", 1)[1] if isinstance(ident, str) and ident.startswith("monster/") else None
            return seen[slug]
        return check

    # ---------- proposition au créateur ----------
    async def finish(self, ctx, task, work: Work) -> str:
        kind, owner, universe = task["kind"], task["target_id"], task["universe_id"]
        if kind == "random_tables":  # une table corrigée par le créateur n'est jamais réécrite (codex)
            stored = await self._call(ctx, "store_proposed_random_tables", {
                "universe_id": universe, "proposal": {"tables": work.data["tables"]}}) or {}
            await self.report(ctx, task, work.revision, "ready", result={
                "written": stored.get("written", []), "skipped_corrected": stored.get("skipped_corrected", []),
                "dropped_rows": work.data["dropped"]})
            return "proposed"
        done = [job for job in work.jobs if job.view is not None]
        if kind == "art_direction":
            return await self.finish_board(ctx, task, work, done)
        if kind == "npc_lines":
            return await self.finish_lines(ctx, task, work, done)
        if not done:
            raise GMError("No candidate produced", reason=next((j.error for j in work.jobs if j.error), "media_failed"))
        if kind == "location_image":  # pas de bloc identité : l'image et sa description restent dans la tâche
            await self.report(ctx, task, work.revision, "ready", result={
                "assets": ["media:" + done[0].view["asset_ids"][0]], "description": work.data["design"]["description"],
                "prompt": work.data["design"]["prompt"]})
            return "generated"
        candidates = []
        for job in done:
            ref = "media:" + job.view["asset_ids"][0]
            made = {key: str(job.view[key])[:limit] for key, limit in (("model", 120), ("provider", 60)) if job.view.get(key)}
            if kind == "npc_portrait":
                candidates.append({"asset_ref": ref, "prompt": work.data["design"]["prompt"][:4000],
                                   "seed": job.meta["seed"], **made})
            elif kind == "npc_voice":
                speech = job.body["speech"]
                candidates.append({"asset_ref": ref, "transcript": speech["text"][:2000], "lang": speech["lang"],
                                   "seed": job.meta["seed"], "params": {"voice_design": speech["voice_design"]}, **made})
            else:
                asset = await self._call(ctx, "get_prepared_asset", {"ident": uuid_of(job.view["asset_ids"][0], "asset/")})
                licence = license_from(asset or {}, ctx.lang)
                if licence is None:
                    raise GMError("Cry without licence", reason="license_missing")
                title = (asset or {}).get("display_title") or job.meta["query"]
                candidates.append({"asset_ref": ref, "title": str(title)[:200], "license": licence, **made})
        facet = {"npc_portrait": "portrait", "npc_voice": "voice", "creature_cry": "cry"}[kind]
        proposal: dict[str, Any] = {"facet": facet, "candidates": candidates}
        if work.data.get("describe"):  # jamais par-dessus la description plus précise du créateur
            proposal["description"] = work.data["design"]["description"][:2000]
        await self._call(ctx, "propose_npc_identity", {"universe_id": universe, "owner_id": owner, "proposal": proposal})
        await self.report(ctx, task, work.revision, "ready", result={"candidates": [c["asset_ref"] for c in candidates]})
        return "proposed"

    async def finish_board(self, ctx, task, work: Work, done: list[Job]) -> str:
        """Planche prête avec ce qui a pu être généré (DAU-10 : jamais bloquante) ; aucune image : la tâche est en erreur.
        `applied_revision` : révision de la fiche que media a appliquée (None : il ne l'a pas lue, charte commune)."""
        made = {job.meta["item"]: job.view["asset_ids"] for job in done if job.view is not None}
        images = [made[item][0] for item in ("npc", "place", "item") if item in made]
        if not images:
            raise GMError("No board image produced", reason=next((j.error for j in work.jobs if j.error), "media_failed"))
        asset = await self._call(ctx, "get_prepared_asset", {"ident": uuid_of(images[0], "asset/")})
        applied = ((asset or {}).get("art_direction") or {}).get("revision")
        subjects = {"npc": "npc_subject", "place": "place_subject", "item": "item_subject"}
        result: dict[str, Any] = {"sheet_revision": work.data["sheet_revision"],
                                  "applied_revision": applied if isinstance(applied, int) else None}
        for item, assets in made.items():
            if item == "music":
                result["music"] = {"assets": ["media:" + ident for ident in assets[:8]],
                                   "description": work.data["board"]["music_description"][:300]}
            else:
                result[item] = {"asset": "media:" + assets[0], "subject": work.data["board"][subjects[item]][:400]}
        await self.report(ctx, task, work.revision, "ready", result=result)
        return "generated"

    async def finish_lines(self, ctx, task, work: Work, done: list[Job]) -> str:
        """Écrit les textes nouveaux et les audios enregistrés avec la voix confirmée. Un texte changé entre-temps par le
        créateur n'est jamais écrasé (le codex a déjà remis la tâche en file)."""
        current = {line["key"]: line for line in
                   ((await self.material(ctx, task)).get("identity") or {}).get("lines") or []}
        voice = work.data["voice"]
        submit: dict[str, dict[str, Any]] = {key: line for key, line in work.data["new"].items() if key not in current}
        fallback = False
        for job in done:
            key, text = job.meta["key"], job.meta["text"]
            if key in current and current[key].get("text") != text or key not in current and key not in submit:
                continue
            if job.view.get("provider") not in agent.CLONING:
                fallback = True  # voix générique de repli : la réplique attend le GPU local, en texte seul d'ici là
                continue
            submit[key] = {"key": key, "text": text, "asset_ref": "media:" + job.view["asset_ids"][0],
                           "voice_asset_ref": voice}
        if submit:
            await self._call(ctx, "set_npc_lines", {"universe_id": task["universe_id"], "owner_id": task["target_id"],
                                                    "submit": {"lines": list(submit.values()), "retire": []}})
        if fallback:
            for job in work.jobs:  # repartiront au prochain passage
                if job.view is not None and job.view.get("provider") not in agent.CLONING:
                    job.ident, job.view = None, None
            work.data["new"] = {}
            return "waiting"
        recorded = sum(1 for line in submit.values() if line.get("asset_ref"))
        if work.jobs and not done:
            # Aucun enregistrement possible (voix de référence refusée par media…) : le créateur doit le savoir.
            raise GMError("No line recorded", reason=next((j.error for j in work.jobs if j.error), "media_failed"))
        await self.report(ctx, task, work.revision, "ready", result={"lines": len(submit), "recorded": recorded})
        return "recorded"

    # ---------- passages ----------
    @in_action  # un passage hors requête : son propre request_id
    async def run(self, *, lang: str = "fr", limit: int = 20, universe: str | None = None) -> dict[str, Any]:
        """Un passage : chaque tâche de la file (au plus `limit`) avance d'un pas, sans jamais attendre un job."""
        if not 1 <= limit <= MAX_TASKS_PER_RUN or lang not in ("fr", "en"):
            raise GMError("Invalid limit", reason="bad_limit")
        cfg = self.s.settings
        run_id = str(uuid.uuid4())
        ctx = self._ctx(run_id, lang)
        tasks = await self.queue(ctx, limit, universe)
        budget = SessionBudget(Limits(cfg.architect_max_tokens, cfg.architect_max_tokens, cfg.architect_max_eur,
                                      cfg.architect_max_eur)).open_turn()
        results: list[dict[str, Any]] = []
        for index, task in enumerate(tasks):
            base = {"universe_id": task["universe_id"], "kind": task["kind"], "target_id": task["target_id"]}
            try:
                outcome = await self.handle(ctx, task, budget)
            except BudgetExceeded:
                results.extend({**{k: t[k] for k in base}, "outcome": "budget_exceeded"} for t in tasks[index:])
                break
            except GMError as exc:
                results.append({**base, "outcome": "unavailable", "error": exc.reason or exc.code})
                continue
            results.append({**base, "outcome": outcome})
            log_event("identity.task", reason=outcome, session_id=ctx.session_id)
        counts: dict[str, int] = {}
        for result in results:
            counts[result["outcome"]] = counts.get(result["outcome"], 0) + 1
        return {"run_id": run_id, "model": cfg.model_for(agent.ROLE), "lang": lang, "results": results, "counts": counts,
                "in_flight": len(self.work), "usage": {"tokens": budget.tokens, "eur": round(budget.eur, 6)}}

    async def watch(self, *, lang: str = "fr", limit: int = 20, universe: str | None = None, interval: float = 30.0,
                    poll: float = 5.0, until_done: bool = False, passes: int | None = None, on_report=None) -> int:
        """Passages en continu. Des jobs en cours : relecture toutes les `poll` secondes ; file vide : pause `interval`.
        `until_done` (lot nocturne, ID-9) s'arrête quand plus rien n'avance : file vide, ou seulement des tâches en
        attente d'un fournisseur."""
        done = 0
        while passes is None or done < passes:
            try:
                report = await self.run(lang=lang, limit=limit, universe=universe)
            except GMError as exc:
                report = {"results": [], "counts": {}, "in_flight": len(self.work), "error": exc.reason or exc.code}
            done += 1
            if on_report is not None:
                on_report(report)
            moving = any(r["outcome"] in ("in_progress", "proposed", "recorded", "skipped") for r in report["results"])
            if until_done and not moving and not report.get("error"):
                break
            if passes is not None and done >= passes:
                break
            await asyncio.sleep(poll if self.work else interval)
        return done
