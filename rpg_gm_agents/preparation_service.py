"""Passage de l'agent de préparation sur la file du codex (CDC Préparation du scénario, lot 1).

Enregistrer une scène, un PNJ ou un lieu dans le Studio la place dans la file de préparation du codex (PS-1, PS-3). Ce
service la vide : pour chaque scène (ou univers), il lit le matériau, ne redemande au modèle que les parties touchées,
puis enregistre les éléments. Avec `GM_AGENTS_PREPARER_MEDIA=on` (lot 2), il demande ensuite leurs fichiers à rpg-media
(voix, image, ambiance de banque) et les rattache aux éléments aux passages suivants ; la demande reste en file tant
qu'un média est en cours. `watch` le fait tourner en continu (`rpg-gm-agents prepare --watch`) : la préparation est
alors déclenchée sans aucune action du créateur. Jamais pendant un tour de jeu : c'est un travail hors partie.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from rpg_gm_agents.agents.identity import CLONING, subject_of
from rpg_gm_agents.agents.prepared_media import (TRANSIENT, bank_fallback, digest, element_in, library_track, license_from,
                                                 music_request, request_for, safe_code, uuid_of)
from rpg_gm_agents.agents.preparer import ROLE, battlemap_elements, error_element, plan, prepare_material, touched
from rpg_gm_agents.agents.songs import write_song
from rpg_gm_agents.config import Limits
from rpg_gm_agents.errors import BudgetExceeded, GMError
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.logging_utils import in_action, log_event
from rpg_gm_agents.mcp_clients.registry import ENGINE, CallContext
from rpg_gm_agents.random_tables import draw_treasure

MAX_OWNERS_PER_RUN = 50
SONGS_PER_RUN = 5  # chansons écrites par passage (lot 5), après les scènes
UNEXPECTED = "unexpected_error"


class PreparationService:
    def __init__(self, services) -> None:
        self.s = services
        # Demandes en erreur inattendue, par révision : laissées de côté par les passages suivants (aucune dépense
        # répétée) jusqu'à une nouvelle révision, c'est-à-dire une modification du créateur.
        self._broken: dict[tuple[str, str], Any] = {}
        self._revisions: dict[tuple[str, str], Any] = {}
        # Raison de chaque demande lue dans la file : `restyle` (direction artistique, lot 4) fait partir ses images en
        # priorité « background », après les autres et hors partie (§7).
        self._reasons: dict[tuple[str, str], Any] = {}

    def _ctx(self, run_id: str, lang: str) -> CallContext:
        return CallContext(view="gm", session_id=f"prepare-{run_id}", turn_id=run_id, lang=lang)

    async def queue(self, ctx: CallContext, limit: int) -> list[tuple[str, str]]:
        """Les `limit` premières demandes de la file, sans celles laissées de côté après une erreur inattendue (page
        suivante si besoin : des demandes en échec en tête de file ne bloquent jamais les autres)."""
        todo: list[tuple[str, str]] = []
        seen: dict[tuple[str, str], Any] = {}
        offset, ended = 0, False
        while len(todo) < limit:
            res = await self.s.registry.call(ENGINE, "get_preparation_queue", {"limit": limit, "offset": offset}, ctx)
            if not res.ok:
                raise GMError("The codex preparation queue is not available", reason=f"queue_{res.error_code}"[:60])
            items = (res.data or {}).get("items", []) if isinstance(res.data, dict) else []
            before = len(seen)
            for item in items:
                if isinstance(item, dict) and item.get("universe_id") and item.get("owner_id"):
                    key = (item["universe_id"], item["owner_id"])
                    seen[key] = item.get("revision")
                    self._reasons[key] = item.get("reason")
                    if key not in todo and (key not in self._broken or self._broken[key] != seen[key]):
                        todo.append(key)
            offset += len(items)
            if len(items) < limit:
                ended = True
                break
            if len(seen) == before:  # page déjà vue : jamais de boucle sans fin sur une file qui n'avance pas
                break
        # Une demande laissée de côté est retentée dès qu'elle change de révision (modification du créateur).
        self._broken = {key: rev for key, rev in self._broken.items()
                        if (key in seen and seen[key] == rev) or (key not in seen and not ended)}
        self._revisions = seen
        return todo[:limit]

    async def prepare_owner(self, ctx: CallContext, universe_id: str, owner_id: str, budget, *, model: str,
                            max_tokens: int, priority: str = "normal", restyle: bool = False) -> dict[str, Any]:
        result: dict[str, Any] = {"universe_id": universe_id, "owner_id": owner_id}
        read = await self.s.registry.call(ENGINE, "get_preparation_material", {"universe_id": universe_id, "owner_id": owner_id}, ctx)
        if not read.ok:
            return {**result, "outcome": "unavailable", "error": read.error_code}
        material = read.data
        revision = int(material.get("request_revision") or 0)
        acknowledge = revision
        try:
            prepared = await prepare_material(self.s.llm, material, budget, lang=ctx.lang, max_tokens=max_tokens)
        except BudgetExceeded:
            raise
        except Exception as exc:
            # Échec du modèle ou du fournisseur (GMError) : les parties touchées passent « à revoir » (en gardant leur
            # dernier contenu) et la demande reste en file pour le prochain passage. Erreur inattendue (un bogue) : même
            # chose, mais la demande est acquittée : la scène ne repart vers le modèle qu'à sa prochaine modification ou
            # regénération, jamais à chaque passage.
            unexpected = not isinstance(exc, GMError)
            if isinstance(exc, GMError):
                result["error"] = exc.reason or exc.code
            else:
                log_event("preparer.owner", logging.ERROR, reason=UNEXPECTED, error_type=type(exc).__name__,
                          session_id=ctx.session_id)
                result["error"] = UNEXPECTED
            existing = material.get("elements") or []
            todo, retire = touched(plan(material, ctx.lang), existing)
            maps = [part for part in todo if part.name.startswith("battlemap:")]  # écrites par le code, sans le modèle
            prepared = {"todo": todo, "retire": [], "elements": [
                error_element(part, key, "generation_failed", existing) for part in todo if part not in maps
                for key in part.todo] + battlemap_elements(material, maps, existing, ctx.lang)}
            acknowledge = revision if unexpected else 0
        if not result.get("error"):
            # Tables aléatoires, lot 2 (TA-7) : un objet du butin tiré par rpg-rules au niveau des créatures de la scène.
            treasure = await draw_treasure(self.s.registry, ctx, material, prepared["elements"], ctx.lang)
            if treasure:
                result["treasure"] = treasure
        elements, pending = prepared["elements"], False
        if self.s.settings.preparer_media and material.get("scene") is not None:
            elements, pending = await self.attach_media(ctx, universe_id, material, prepared, priority=priority,
                                                        restyle=restyle)
            await self.store_fallback_map(ctx, universe_id, material, elements)
            if pending:
                acknowledge = 0  # un média tourne encore : la demande repasse en fin de file, sans nouvel appel au modèle
        submit = {"request_revision": acknowledge, "generator": {"agent": ROLE, "model": model},
                  "elements": elements, "retire": prepared["retire"]}
        themes = prepared.get("sensitive_themes")
        if themes:
            submit["sensitive_themes"] = themes  # garde-fous GF-5 : le codex ne l'écrit que si le scénario n'en déclare aucun
        if not elements and not prepared["retire"] and not themes and acknowledge == 0 and not result.get("error") and not pending:
            return {**result, "outcome": "unchanged", "generated": [], "written": 0}
        stored = await self.s.registry.call(ENGINE, "store_prepared_elements",
                                            {"universe_id": universe_id, "owner_id": owner_id, "submit": submit}, ctx)
        if not stored.ok:
            return {**result, "outcome": "unavailable", "error": stored.error_code}
        report = stored.data or {}
        changed = prepared["todo"] or prepared["retire"] or len(elements) > len(prepared["elements"]) or elements != prepared["elements"]
        outcome = ("failed" if result.get("error") else "media_pending" if pending
                   else "prepared" if changed else "unchanged")
        return {**result, "outcome": outcome, "generated": [part.name for part in prepared["todo"]],
                "written": len(report.get("written", [])), "skipped_corrected": report.get("skipped_corrected", []),
                "retired": report.get("retired", []),
                "errors": sum(1 for element in elements if element.get("status") == "error"),
                **({"treasure": result["treasure"]} if result.get("treasure") else {})}

    async def store_fallback_map(self, ctx: CallContext, universe_id: str, material: dict[str, Any],
                                 elements: list[dict[str, Any]]) -> None:
        """Carte 2D de secours (DC-16) : une scène à rencontre dont le lieu n'est sur aucune carte reçoit l'image de combat
        de sa rencontre, dès qu'elle est prête. Le codex ne remplace jamais rien (`skipped`) ; une panne ne bloque pas la scène."""
        location = material.get("location") or {}
        if not location.get("id") or not material.get("encounters") or material.get("location_map"):
            return
        merged = {(e["kind"], e["key"]): e for e in material.get("elements") or []}
        merged.update({(e["kind"], e["key"]): e for e in elements})
        present = {e["id"] for e in material["encounters"]}  # l'image d'une rencontre retirée de la scène ne sert pas
        image = next((e for (kind, key), e in sorted(merged.items()) if kind == "image" and key in present
                      and e.get("status") == "ready" and (e.get("media") or {}).get("assets")), None)
        if image is None:
            return
        res = await self.s.registry.call(ENGINE, "store_fallback_map", {
            "universe_id": universe_id, "location_id": location["id"], "map": {"asset_ref": image["media"]["assets"][0]}}, ctx)
        if not res.ok:
            log_event("preparer.fallback_map", logging.WARNING, reason=str(res.error_code)[:60], session_id=ctx.session_id)

    async def attach_media(self, ctx: CallContext, universe_id: str, material: dict[str, Any],
                           prepared: dict[str, Any], *, priority: str = "normal",
                           restyle: bool = False) -> tuple[list[dict[str, Any]], bool]:
        """Demande ou rattache le média de chaque élément de la scène (lot 2). Rend les éléments à enregistrer (ceux de
        l'étape texte, plus ceux dont le média a avancé) et si un média est encore en cours.

        Un élément corrigé à la main ou improvisé n'est jamais touché (PS-6) ; un élément en erreur attend une
        modification ou une regénération demandée par le créateur."""
        existing = {(e["kind"], e["key"]): e for e in material.get("elements") or [] if not e.get("improvised")}
        locked = {key for key, e in existing.items() if e.get("corrected")}
        retired = {(r["kind"], r["key"]) for r in prepared["retire"]}
        written = {(e["kind"], e["key"]): e for e in prepared["elements"]}
        current = {key: e for key, e in existing.items() if key not in retired and key not in locked}
        current.update(written)
        out = dict(written)
        pending = False
        universe_ref = "codex:" + universe_id
        for key, element in current.items():
            if element.get("status") == "error":
                continue
            spec = request_for(element, universe_ref, ctx.lang, self.s.settings, material.get("identities"),
                               subject_of(material.get("owner_id")))
            if spec is None:
                continue
            tool, body = spec
            media = element.get("media") or {}
            carry = None
            music_body = None
            if element["kind"] == "music":
                scene_id = material.get("owner_id")
                track = library_track(material.get("music"), scene_id)
                if track is not None:
                    # Un morceau de la bibliothèque de l'univers (gardé, sinon à écouter) remplace la musique de l'élément.
                    if media.get("assets") != [track["asset_ref"]]:
                        out[key] = {**element_in(element), "status": "ready", "error_code": None, "origin": "generated",
                                    "license": None, "data": {**(element.get("data") or {}), "music_id": track["id"]},
                                    "media": {"assets": [track["asset_ref"]], "music": {"track": track["id"]}}}
                    continue
                primary = digest(tool, body)
                if media.get("bank_input") == primary and media.get("music"):
                    # La banque n'a rien trouvé pour cette requête et un morceau sur mesure est demandé : en attendant,
                    # le morceau le plus proche de la bibliothèque libre (MG-1), cherché par le ton de la scène.
                    carry = {"bank_input": primary, "music": media["music"]}
                    spec = bank_fallback(element, universe_ref, ctx.lang, self.s.settings)
                    if spec is None:
                        out[key] = self._media_failed(element_in(element), primary, None, "sound_not_found", carry)
                        continue
                    tool, body = spec
                elif priority == "normal":  # jamais pour une scène anticipée : elle se joue bientôt (MG-3)
                    waiting = any(r.get("scene_id") == scene_id and r.get("status") == "pending"
                                  for r in (material.get("music") or {}).get("requests") or [])
                    request = None if waiting else music_request(element, material["universe"], ctx.lang, scene_id)
                    music_body = {"universe_id": universe_id, "request": request} if request else None
            want = digest(tool, body)
            if media.get("input") == want and (media.get("assets") or media.get("error")):
                continue  # déjà rattaché (ou en échec) pour cette demande exacte
            step = "background" if restyle and priority == "normal" and tool == "prepare_image" else priority
            updated = await self._media_step(ctx, element_in(element), tool, body, want,
                                             media.get("job") if media.get("input") == want else None, step,
                                             music_body=music_body, carry=carry)
            if updated is not None:
                out[key] = updated
                pending = pending or updated["status"] == "in_progress"
            else:
                pending = True  # lecture du job impossible pour l'instant : on repassera
        return list(out.values()), pending

    async def _media_step(self, ctx: CallContext, element: dict[str, Any], tool: str, body: dict[str, Any], want: str,
                          job_id: str | None, priority: str = "normal", *, music_body: dict[str, Any] | None = None,
                          carry: dict[str, Any] | None = None) -> dict[str, Any] | None:
        reg = self.s.registry
        try:
            if job_id is None:
                # Hors de l'empreinte `want` : une demande anticipée et la préparation ordinaire visent le même job.
                send = {**body, "priority": priority} if priority != "normal" else body
                res = await reg.call(ENGINE, tool, {"body": send}, ctx)
                if not res.ok:
                    return self._media_failed(element, want, None, res.error_code, carry)
                job = res.data or {}
                if not isinstance(job.get("id"), str):
                    return self._media_failed(element, want, None, "media_invalid_response")
            else:
                res = await reg.call(ENGINE, "get_prepared_job", {"ident": uuid_of(job_id, "job/")}, ctx)
                if not res.ok:
                    return None if res.error_code in TRANSIENT else self._media_failed(element, want, job_id, res.error_code,
                                                                                       carry)
                job = res.data or {}
                if priority == "anticipated" and job.get("status") == "queued" and job.get("priority") != priority:
                    # Déjà en file en priorité ordinaire : la même demande, anticipée, le fait passer devant (même job).
                    raised = await reg.call(ENGINE, tool, {"body": {**body, "priority": priority}}, ctx)
                    if raised.ok and isinstance(raised.data, dict) and isinstance(raised.data.get("id"), str):
                        job = raised.data  # le même job, ou celui qui le remplace s'il vient d'échouer : suivi, jamais orphelin
            ident = job.get("id") or job_id
            if job.get("status") == "failed":
                if carry is None and element["kind"] == "music" and safe_code(job.get("error_code")) == "sound_not_found":
                    return await self._ask_music(ctx, element, want, music_body)
                return self._media_failed(element, want, ident, job.get("error_code"), carry)
            if job.get("status") != "done" or not job.get("asset_ids"):
                return {**element, "status": "in_progress", "error_code": None,
                        "media": {"input": want, "job": ident, **(carry or {})}}
            if (body.get("speech") or {}).get("reference_asset_id") and job.get("provider") not in CLONING:
                # Voix générique de repli (GPU local arrêté) : la réplique attend le retour de la voix du PNJ.
                return {**element, "status": "in_progress", "error_code": None, "media": {"input": want}}
            assets = ["media:" + str(asset) for asset in job["asset_ids"]]
            done = {**element, "status": "ready", "error_code": None,
                    "media": {"input": want, "job": ident, "assets": assets, **(carry or {})}}
            if element["kind"] == "music":
                read = await reg.call(ENGINE, "get_prepared_asset", {"ident": uuid_of(assets[0], "asset/")}, ctx)
                if not read.ok:
                    return None if read.error_code in TRANSIENT else self._media_failed(element, want, ident, read.error_code,
                                                                                         carry)
                licence = license_from(read.data or {}, ctx.lang)
                if licence is None:
                    return self._media_failed(element, want, ident, "license_missing", carry)
                done.update(origin="sound_bank", license=licence)
            return done
        except GMError as exc:
            return self._media_failed(element, want, job_id, exc.reason or exc.code, carry)

    async def _ask_music(self, ctx: CallContext, element: dict[str, Any], want: str,
                         music_body: dict[str, Any] | None) -> dict[str, Any]:
        """La banque libre n'a rien qui colle : demande un morceau sur mesure au codex (MG-2), qui soumet le job à rpg-media
        et le suit ; une seule fois pour cette requête. Génération impossible ou refusée (PC éteint : `service_unavailable`)
        : on le note et la bibliothèque libre reste la source, la préparation n'est jamais bloquée. Les versions arrivent
        « à écouter » dans la bibliothèque de l'univers ; la scène repart alors en file (raison `music`)."""
        record: dict[str, Any] = {"skipped": True}
        if music_body is not None:
            try:
                res = await self.s.registry.call(ENGINE, "request_universe_music", music_body, ctx)
                made = res.data if res.ok and isinstance(res.data, dict) else {}
                record = ({"input": digest("request_universe_music", music_body), "request": made["id"]}
                          if isinstance(made.get("id"), str)
                          else {"error": safe_code(res.error_code or "media_invalid_response")})
            except GMError as exc:
                record = {"error": safe_code(exc.reason or exc.code)}
        return {**element, "status": "in_progress", "error_code": None,
                "media": {"input": want, "bank_input": want, "music": record}}

    @staticmethod
    def _media_failed(element: dict[str, Any], want: str, job_id: str | None, code: Any,
                      carry: dict[str, Any] | None = None) -> dict[str, Any]:
        """Échec passager : nouvelle demande au prochain passage ; sinon l'élément passe « à revoir » (PS-5 : il garde son
        texte et ne bloque pas la scène)."""
        code = safe_code(code)
        if code in TRANSIENT:
            return {**element, "status": "in_progress", "error_code": None, "media": {"input": want, **(carry or {})}}
        media = {"input": want, "error": code, **({"job": job_id} if job_id else {}), **(carry or {})}
        return {**element, "status": "error", "error_code": code, "media": media}

    @in_action  # un passage hors requête : son propre request_id
    async def run(self, *, lang: str = "fr", owners: list[tuple[str, str]] | None = None, limit: int = 10,
                  priority: str = "normal") -> dict[str, Any]:
        """Prépare `owners` ((univers, scène ou univers)), ou les `limit` premières demandes de la file du codex.
        `priority="anticipated"` : ce qui arrive bientôt en partie, généré avant le reste par rpg-media (lot 5)."""
        if not 1 <= limit <= MAX_OWNERS_PER_RUN or lang not in ("fr", "en"):
            raise GMError("Invalid limit", reason="bad_limit")
        cfg = self.s.settings
        run_id = str(uuid.uuid4())
        ctx = self._ctx(run_id, lang)
        todo = list(dict.fromkeys(owners))[:limit] if owners else await self.queue(ctx, limit)
        budget = SessionBudget(Limits(cfg.preparer_max_tokens, cfg.preparer_max_tokens, cfg.preparer_max_eur,
                                      cfg.preparer_max_eur)).open_turn()
        model = cfg.model_for(ROLE)
        results: list[dict[str, Any]] = []
        for index, (universe_id, owner_id) in enumerate(todo):
            try:
                result = await self.prepare_owner(ctx, universe_id, owner_id, budget, model=model,
                                                  max_tokens=min(4000, cfg.preparer_max_tokens // 4), priority=priority,
                                                  restyle=not owners and self._reasons.get((universe_id, owner_id)) == "restyle")
            except BudgetExceeded:
                results.extend({"universe_id": u, "owner_id": o, "outcome": "budget_exceeded"} for u, o in todo[index:])
                break
            except GMError as exc:
                result = {"universe_id": universe_id, "owner_id": owner_id, "outcome": "failed", "error": exc.reason or exc.code}
            except Exception as exc:  # un bogue sur une demande n'arrête pas le passage : les suivantes sont traitées
                log_event("preparer.owner", logging.ERROR, reason=UNEXPECTED, error_type=type(exc).__name__,
                          session_id=ctx.session_id)
                result = {"universe_id": universe_id, "owner_id": owner_id, "outcome": "failed", "error": UNEXPECTED}
            if result.get("error") == UNEXPECTED and not owners:
                # Laissée de côté par les passages suivants, même si la demande reste en file (média en cours, bogue
                # après l'étape du modèle) : aucune dépense répétée.
                self._broken[(universe_id, owner_id)] = self._revisions.get((universe_id, owner_id))
            results.append(result)
            log_event("preparer.owner", reason=result["outcome"], session_id=ctx.session_id)
        songs: list[dict[str, Any]] = []
        if not owners and not any(result["outcome"] == "budget_exceeded" for result in results):
            try:
                songs = await self._write_songs(ctx, budget)
            except BudgetExceeded:
                songs = [{"outcome": "budget_exceeded"}]
        counts: dict[str, int] = {}
        for result in results:
            counts[result["outcome"]] = counts.get(result["outcome"], 0) + 1
        return {"run_id": run_id, "model": model, "lang": lang, "results": results, "counts": counts,
                "songs": songs, "usage": {"tokens": budget.tokens, "eur": round(budget.eur, 6)}}

    @in_action
    async def write_songs(self, *, lang: str = "fr", limit: int = SONGS_PER_RUN) -> list[dict[str, Any]]:
        """Un passage d'écriture des chansons seul (tests, ligne de commande)."""
        cfg = self.s.settings
        budget = SessionBudget(Limits(cfg.preparer_max_tokens, cfg.preparer_max_tokens, cfg.preparer_max_eur,
                                      cfg.preparer_max_eur)).open_turn()
        return await self._write_songs(self._ctx(str(uuid.uuid4()), lang), budget, limit=limit)

    async def _write_songs(self, ctx: CallContext, budget, *, limit: int = SONGS_PER_RUN) -> list[dict[str, Any]]:
        """Chansons du monde du jeu (lot 5) : paroles écrites depuis le lore, puis enregistrées dans le codex pour la
        validation du créateur. Codex injoignable : la chanson attend le passage suivant ; modèle en panne : échec enregistré,
        le créateur redemande une écriture."""
        listed = await self.s.registry.call(ENGINE, "list_songs_to_write", {"limit": limit}, ctx)
        items = (listed.data or {}).get("items", []) if listed.ok and isinstance(listed.data, dict) else []
        report: list[dict[str, Any]] = []
        for song in items:
            if not isinstance(song, dict) or not song.get("id") or not song.get("universe_id"):
                continue
            owner = song.get("scene_id") or song["universe_id"]
            read = await self.s.registry.call(ENGINE, "get_preparation_material",
                                              {"universe_id": song["universe_id"], "owner_id": owner}, ctx)
            if not read.ok:
                report.append({"song_id": song["id"], "outcome": "unavailable", "error": read.error_code})
                continue
            try:
                written = await write_song(self.s.llm, song, read.data, budget)
            except BudgetExceeded:
                raise
            except GMError as exc:
                # Échec enregistré (jamais retenté en boucle à chaque passage) : le créateur redemande une écriture.
                report.append({"song_id": song["id"], "outcome": "failed", "error": exc.reason or exc.code})
                written = {"error_code": "generation_failed"}
            stored = await self.s.registry.call(ENGINE, "store_song_lyrics", {
                "universe_id": song["universe_id"], "song_id": song["id"],
                "lyrics": {"expected_revision": song.get("revision"), **written}}, ctx)
            if written.get("error_code") == "generation_failed":
                continue
            outcome = "unavailable" if not stored.ok else "refused" if written.get("error_code") else "written"
            report.append({"song_id": song["id"], "outcome": outcome})
            log_event("preparer.song", reason=outcome, session_id=ctx.session_id)
        return report

    async def watch(self, *, lang: str = "fr", limit: int = 10, interval: float = 30.0, passes: int | None = None,
                    on_report=None) -> int:
        """Vide la file en continu : un passage, puis une pause si la file était vide ou en échec. Rend le nombre de passages."""
        done = 0
        while passes is None or done < passes:
            try:
                report = await self.run(lang=lang, limit=limit)
            except GMError as exc:
                report = {"results": [], "counts": {}, "error": exc.reason or exc.code}
            except Exception as exc:  # le service continu ne s'arrête jamais sur un bogue : pause, puis passage suivant
                log_event("preparer.owner", logging.ERROR, reason=UNEXPECTED, error_type=type(exc).__name__)
                report = {"results": [], "counts": {}, "error": UNEXPECTED}
            done += 1
            if on_report is not None:
                on_report(report)
            busy = (any(r["outcome"] == "prepared" for r in report["results"])
                    or any(r.get("outcome") == "written" for r in report.get("songs") or [])) and not report["counts"].get("budget_exceeded")
            if passes is not None and done >= passes:
                break
            await asyncio.sleep(0 if busy else interval)
        return done
