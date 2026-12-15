"""Préparation anticipée pendant la partie (CDC « Accès rapide aux tables », lot 5 : ART-14, ART-15, ART-17, ART-18).

Après chaque tour, le service lit la scène où joue le groupe (table), puis ce qui arrive bientôt (codex `get_upcoming` :
la scène en cours et ses suites, avec leurs PNJ, rencontres et éléments préparés). Une scène proche qui n'est pas prête
passe par la préparation ordinaire (`PreparationService`) : textes manquants, carte de combat de ses rencontres, puis
voix, images et ambiances demandées à rpg-media en priorité `anticipated`, devant les autres jobs. Une scène qui sort de
l'horizon (le groupe a pris un autre chemin) voit ses jobs encore en file annulés ; ce qui est déjà fait reste dans les
éléments préparés de l'univers, pour une séance suivante (ART-18).

Rien n'est envoyé à la table ni aux joueurs : les éléments préparés sont « MJ seul » et les médias de préparation ne
sont lisibles par aucun joueur ; ils n'apparaissent qu'au moment où le MJ (ou le MJ IA) les joue (ART-17). Actif avec
les médias de la préparation (`GM_AGENTS_PREPARER_MEDIA=on`). Jamais attendu par un tour ; une panne ne bloque rien.
"""
from __future__ import annotations

import asyncio
import uuid
from typing import Any

from rpg_gm_agents.errors import GMError
from rpg_gm_agents.logging_utils import in_action, log_event
from rpg_gm_agents.mcp_clients.registry import ENGINE, CallContext

DEPTH = 1  # le court terme probable : la scène en cours et ses suites directes
MAX_HORIZON = 6  # scènes préparées au plus par passage


def needs(scene: dict[str, Any]) -> bool:
    """Une scène proche à (re)préparer : jamais préparée, un élément pas encore prêt, ou une rencontre sans carte."""
    prepared = scene.get("prepared") or []
    # Improvisé, corrigé à la main ou en erreur (« à revoir ») : la préparation ne les fait plus avancer.
    pending = [e for e in prepared if not e.get("ready") and not e.get("improvised") and not e.get("corrected")
               and e.get("status") != "error"]
    return (not prepared or bool(pending)
            or any(not encounter.get("battlemap") for encounter in scene.get("encounters") or []))


class Anticipation:
    def __init__(self, services, scenes) -> None:
        self.s, self.scenes = services, scenes
        self._horizon: dict[str, tuple[str, set[str]]] = {}  # campagne -> (univers, scènes de l'horizon)
        self._running: set[str] = set()
        self._tasks: set[asyncio.Task] = set()

    @property
    def enabled(self) -> bool:
        return bool(self.s.settings.preparer_media)

    def after_turn(self, session_id: str, ctx: CallContext | None) -> None:
        """Après un tour (verrou relâché) : en tâche de fond, une seule à la fois par campagne."""
        if not self.enabled or ctx is None or not ctx.campaign_ref or ctx.campaign_ref in self._running:
            return
        task = asyncio.create_task(self._follow(session_id, ctx))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _follow(self, session_id: str, ctx: CallContext) -> None:
        try:
            overview = await self.scenes.overview(session_id, ctx.lang)
            current = (overview or {}).get("current") if isinstance(overview, dict) else None
            scene_id = current.get("scene_id") if isinstance(current, dict) else None
            if isinstance(scene_id, str):
                await self.run(ctx, scene_id)
        except Exception as exc:  # noqa: BLE001 - table, codex ou media indisponible : le prochain tour réessaie
            log_event("anticipation.failed", reason=type(exc).__name__, session_id=session_id)

    @in_action  # un passage hors requête : son propre request_id
    async def run(self, ctx: CallContext, scene_id: str) -> dict[str, Any]:
        """Prépare ce qui arrive bientôt depuis `scene_id` ; annule ce qui ne l'est plus. Rend un court relevé."""
        campaign = ctx.campaign_ref or ""
        if campaign in self._running:
            return {"outcome": "busy"}
        self._running.add(campaign)
        try:
            read = CallContext(view="gm", session_id=ctx.session_id, turn_id=f"anticipate-{uuid.uuid4()}",
                               campaign_ref=campaign, universe_ref=ctx.universe_ref, edition_id=ctx.edition_id, lang=ctx.lang)
            res = await self.s.registry.call(ENGINE, "get_upcoming", {"scene_id": scene_id, "depth": DEPTH}, read)
            if not res.ok or not isinstance(res.data, dict):
                raise GMError("The codex upcoming scenes are not available", reason=f"upcoming_{res.error_code}"[:60])
            universe = res.data.get("universe_id")
            if not isinstance(universe, str):
                raise GMError("The codex upcoming scenes are not available", reason="upcoming_invalid_response")
            scenes = [s for s in res.data.get("scenes") or [] if isinstance(s, dict) and isinstance(s.get("id"), str)]
            horizon = {s["id"] for s in scenes[:MAX_HORIZON]}
            todo = [(universe, s["id"]) for s in scenes[:MAX_HORIZON] if needs(s)]
            dropped = self._dropped(campaign, universe, horizon)
            self._horizon[campaign] = (universe, horizon)  # avant la préparation : une autre campagne n'annule pas ses jobs
            cancelled = await self._cancel(read, *dropped, kept=horizon | self._others(campaign, universe))
            report: dict[str, Any] = {"results": [], "counts": {}}
            if todo:
                from rpg_gm_agents.preparation_service import PreparationService
                report = await PreparationService(self.s).run(lang=self.s.settings.preparer_lang, owners=todo,
                                                              limit=len(todo), priority="anticipated")
            log_event("anticipation.pass", reason="prepared" if todo else "ready", session_id=ctx.session_id)
            return {"outcome": "prepared" if todo else "ready", "scene_id": scene_id, "horizon": sorted(horizon),
                    "prepared": [owner for _, owner in todo], "counts": report.get("counts", {}), "cancelled": cancelled}
        finally:
            self._running.discard(campaign)

    def _dropped(self, campaign: str, universe: str, horizon: set[str]) -> tuple[str, list[str]]:
        previous_universe, previous = self._horizon.get(campaign, (universe, set()))
        return previous_universe, sorted(previous - horizon - self._others(campaign, previous_universe))

    def _others(self, campaign: str, universe: str) -> set[str]:
        """Scènes proches des autres campagnes du même univers : les jobs de préparation leur sont communs."""
        return set().union(*(scenes for key, (u, scenes) in self._horizon.items() if key != campaign and u == universe))

    async def _jobs(self, ctx: CallContext, universe: str, owner: str) -> set[str]:
        read = await self.s.registry.call(ENGINE, "get_preparation_material", {"universe_id": universe, "owner_id": owner}, ctx)
        if not read.ok or not isinstance(read.data, dict):
            return set()
        return {job for element in read.data.get("elements") or [] if element.get("status") == "in_progress"
                and isinstance(job := (element.get("media") or {}).get("job"), str)}

    async def _cancel(self, ctx: CallContext, universe: str, owners: list[str], *, kept: set[str]) -> list[str]:
        """Jobs anticipés encore en file des scènes devenues improbables : annulés (rpg-media refuse les autres). Une
        demande identique est un seul job pour plusieurs scènes : jamais celui d'une scène encore proche."""
        cancelled: list[str] = []
        if not owners:
            return cancelled
        prepare = CallContext(view="gm", session_id=ctx.session_id, turn_id=ctx.turn_id, lang=ctx.lang)
        dropped: set[str] = set().union(*[await self._jobs(prepare, universe, owner) for owner in owners])
        if dropped:
            dropped -= set().union(*[await self._jobs(prepare, universe, owner) for owner in sorted(kept)])
        for job in sorted(dropped):
            res = await self.s.registry.call(ENGINE, "cancel_prepared_job", {"ident": job.removeprefix("job/")}, prepare)
            if res.ok and isinstance(res.data, dict) and res.data.get("error_code") == "cancelled":
                cancelled.append(job)
        return cancelled

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
