"""Outils de jeu de la passerelle « Claude comme MJ » (CDC Claude comme MJ IA, lot 3 : CM-7 à CM-11 ; lot 4 : CM-12 ;
lot 5 : CM-19, plusieurs Claude MJ ; lot 7 : états, zones d'effet et combat du CM-4, manquants à la recette).

Le Claude du membre MJ ne touche jamais la table directement : la passerelle relaie ses appels au MCP de rpg-table avec
le jeton de service de gm-agents et le sujet du membre (`operator_sub`), que la table revérifie (l'hôte l'a désigné dans
sa console, le membre est toujours MJ de la campagne au hub). La table fait foi : suspension par l'hôte, narration qui
cite une difficulté, action déjà répondue… ses refus reviennent à Claude avec leur code et une consigne.

Plusieurs Claude MJ : la table dit le rôle de ce Claude (principal ou assistant, choisi par l'hôte). Un assistant suit la
partie et propose au principal par des notes ; narrer, demander un jet, changer le mode ou écrire le résumé lui sont
refusés ici (`claude_assistant_only`) — la table refuse aussi de sa main la narration et le résumé.

Idempotence : une narration rejouée après une coupure porte la même opération (dérivée du membre, de la table et du
contenu), un jet identique à un jet encore ouvert n'est pas redemandé, un mode déjà affiché n'est pas rechangé.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from uuid import NAMESPACE_URL, uuid4, uuid5

from rpg_gm_agents.errors import GMError, UpstreamUnavailable
from rpg_gm_agents.logging_utils import log_event
from rpg_gm_agents.mcp_clients.backend import HttpMcpBackend
from rpg_gm_agents.mcp_clients.tokens import outgoing_request_id

WAIT_DEFAULT_S = 50  # sous les ~60 s d'un appel d'outil côté client MCP ; la table borne de son côté (TABLE_CLAUDE_WAIT_MAX_S)
SESSION_CACHE_S = 10.0
MODES = ("narration", "exploration", "combat")
READ_TOOLS = frozenset({"claude_find_sessions", "claude_wait_for_event", "claude_current_state", "claude_session_summary",
                        "get_table_state", "list_hidden_rolls", "claude_log_tool", "get_prepared_scenes",
                        "get_party_vision", "get_pinned_drawings", "list_market_stalls"})
HINTS = {  # consignes rendues à Claude avec les refus de la table (codes stables)
    "hidden_difficulty_cited": "Ne citez jamais une difficulté (DD, seuil, nombre à battre) : narrez seulement l'issue.",
    "ai_gm_suspended": "L'hôte a suspendu le MJ IA ou repris la main : n'écrivez rien, rappelez gm_wait_for_event.",
    "ambiance_locked": "Le MJ a verrouillé l'ambiance sonore : gardez-la, ne la redemandez pas.",
    "claude_not_designated": "L'hôte ne vous a pas confié cette table : il choisit « Claude de <membre> » dans sa console.",
    "no_table_session": "Aucune table de cette campagne ne vous est confiée : demandez à l'hôte de vous choisir comme MJ IA.",
    "ai_provider_not_accepted": ("L'hôte n'a pas confié le MJ IA de cette partie à votre abonnement Claude, ou votre accord "
                                 "manque : acceptez la demande dans « Mes fournisseurs d'IA » du hub."),
    "claude_operator_not_gm": "Vous n'êtes plus MJ de cette campagne au hub.",
    "claude_assistant_only": ("Vous êtes MJ assistant : seul le MJ principal parle à la table, demande les jets, change le "
                              "mode, pose les états et les zones et mène le combat. Proposez-lui par gm_send_note ; il garde "
                              "le dernier mot."),
    "conflict": "La table a changé pendant l'appel : relisez gm_current_state, puis recommencez si c'est encore utile.",
    "action_not_pending": "Cette action a déjà reçu sa réponse ou a été annulée : ne la narrez pas deux fois.",
    "roll_not_pending": "Ce jet n'attend pas d'issue (pas encore lancé, déjà narré ou annulé).",
    "session_paused": "La partie est en pause : attendez sa reprise (gm_wait_for_event).",
    "session_ended": "La partie est terminée : écrivez le résumé de session si ce n'est pas fait.",
    "human_gm_required": "Seul le MJ peut faire cela.",
    "validation_error": "Arguments refusés par la table : relisez la description de l'outil.",
    "turn_review_refused": ("Narration refusée par la relecture des garde-fous, rien n'est parti à la table : réécrivez-la "
                            "sans ce que disent les raisons (reasons), en donnant ses citations (cites). Encore refusée à "
                            "ce tour, les phrases en cause seront retirées."),
}


def _bare_stall(stall_id: str) -> str:
    """La table rend `market-stall/<uuid>` mais prend l'UUID seul."""
    return str(stall_id).removeprefix("market-stall/")


def _without_haggle_dc(value: Any) -> Any:
    """Le compte du membre lit les résultats d'outils : la difficulté du marchandage n'y paraît jamais."""
    if isinstance(value, dict):
        return {k: _without_haggle_dc(v) for k, v in value.items() if k != "haggle_dc"}
    if isinstance(value, list):
        return [_without_haggle_dc(v) for v in value]
    return value


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class PlayRefused(GMError):
    """Refus métier de la table pour Claude : code conservé, consigne jointe."""
    code = "table_refused"

    def __init__(self, reason: str):
        super().__init__(reason, reason=reason)


@dataclass(frozen=True)
class PlayContext:
    operator_sub: str
    campaign_ref: str
    lang: str
    request_id: str
    universe_ref: str | None = None
    edition_id: str | None = None


class ClaudeTable:
    """Client MCP de rpg-table pour la passerelle : jeton de service gm-agents, sujet du membre, délais propres à l'attente."""

    def __init__(self, tokens, backend, *, wait_backend=None, clock: Callable[[], float] = time.monotonic, router=None,
                 review=None):
        self.tokens, self.backend, self.clock = tokens, backend, clock
        self.router = router  # llm/members.MemberRouter : fournisseur choisi par l'hôte au hub (façon « abonnement Claude »)
        self.review = review  # claude_review.GatewayReview : relecture des narrations (garde-fous, lot 7)
        self.wait_backend = wait_backend or backend
        self.sessions: dict[tuple[str, str], tuple[float, str | None, str]] = {}  # (expiration, table, rôle)
        self.turns: dict[tuple[str, str], int] = {}  # curseur du dernier appel d'attente : distingue deux tours d'un retry

    @classmethod
    def from_services(cls, services, env) -> "ClaudeTable | None":
        table = getattr(services, "table", None)
        backend = getattr(table, "backend", None)
        if backend is None:
            return None
        url = env.get("TABLE_MCP_URL")
        wait_backend = HttpMcpBackend(url, timeout=float(env.get("GM_AGENTS_CLAUDE_WAIT_S", WAIT_DEFAULT_S)) + 20) \
            if url and isinstance(backend, HttpMcpBackend) else None
        reviewer = getattr(getattr(services, "turns", None), "reviewer", None)
        from rpg_gm_agents.claude_review import GatewayReview
        return cls(services.tokens, backend, wait_backend=wait_backend, router=getattr(services.llm, "router", None),
                   review=GatewayReview(reviewer, services.llm) if reviewer is not None else None)

    async def call(self, tool: str, arguments: dict[str, Any], *, timeout: float = 15.0) -> dict[str, Any]:
        scopes = ["table:read"] if tool in READ_TOOLS else ["table:state", "table:write"]
        token = await self.tokens.token("rpg-table", scopes, view="gm")
        backend = self.wait_backend if tool == "claude_wait_for_event" else self.backend
        try:
            result = await asyncio.wait_for(backend.call(tool, arguments, token=token, request_id=outgoing_request_id()),
                                            timeout=timeout)
        except asyncio.TimeoutError:
            raise UpstreamUnavailable(reason="table_unavailable") from None
        if not result.ok:
            code = result.error_code or "table_refused"
            if code in ("upstream_unavailable", "service_unavailable", "internal_error"):
                raise UpstreamUnavailable(reason="table_unavailable")
            raise PlayRefused(code)
        return result.data if isinstance(result.data, dict) else {}

    async def session(self, ctx: PlayContext, *, fresh: bool = False) -> str:
        return (await self.seat(ctx, fresh=fresh))[0]

    async def seat(self, ctx: PlayContext, *, fresh: bool = False) -> tuple[str, str]:
        """La table confiée à ce Claude et son rôle (« principal » ou « assistant ») ; le principal d'abord."""
        key = (ctx.campaign_ref, ctx.operator_sub)
        hit = self.sessions.get(key)
        if hit and hit[0] > self.clock() and not fresh and hit[1]:
            return hit[1], hit[2]
        items = await self.tables(ctx)
        items.sort(key=lambda i: i.get("role") == "assistant")
        session, role = (items[0]["session_id"], items[0].get("role") or "principal") if items else (None, "principal")
        if session is not None and self.router is not None:
            # Fournisseurs d'IA en production, lot 3 : si l'hôte a choisi au hub qui fait tourner le MJ IA, seul le membre
            # désigné pour son abonnement Claude, et qui a accepté, mène la partie par la passerelle.
            from rpg_gm_agents.errors import LLMUnavailable
            try:
                allowed = await self.router.gateway_allowed(session, ctx.operator_sub)
            except LLMUnavailable:
                raise UpstreamUnavailable(reason="hub_unavailable") from None
            if not allowed:
                raise PlayRefused("ai_provider_not_accepted")
        self.sessions[key] = (self.clock() + SESSION_CACHE_S, session, role)
        if len(self.sessions) > 1024:
            self.sessions.pop(next(iter(self.sessions)))
        if session is None:
            raise PlayRefused("no_table_session")
        return session, role

    async def tables(self, ctx: PlayContext) -> list[dict[str, Any]]:
        data = await self.call("claude_find_sessions", {"campaign_ref": ctx.campaign_ref, "operator_sub": ctx.operator_sub})
        return [i for i in data.get("items", []) if isinstance(i, dict) and isinstance(i.get("session_id"), str)]

    async def lead(self, ctx: PlayContext) -> str:
        """Table du MJ principal : un assistant ne parle jamais à la table (CM-19). Le rôle est relu sans cache avant toute
        écriture : la table ne connaît pas l'opérateur des jets et du mode, la passerelle est seule à les garder."""
        session, role = await self.seat(ctx, fresh=True)
        if role == "assistant":
            raise PlayRefused("claude_assistant_only")
        return session

    async def at_table(self, ctx: PlayContext, tool: str, arguments: dict[str, Any], **kwargs) -> dict[str, Any]:
        session = await self.session(ctx)
        args = {"session_id": session, "operator_sub": ctx.operator_sub, **arguments}
        try:
            return await self.call(tool, args, **kwargs)
        except PlayRefused as refusal:
            if refusal.reason != "claude_not_designated":
                raise
            self.sessions.pop((ctx.campaign_ref, ctx.operator_sub), None)  # l'hôte a changé de MJ : relire au prochain appel
            raise

    # ---- outils exposés à Claude ----
    async def wait(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        body = {k: args[k] for k in ("timeout_s", "since_seq") if k in args}
        body["timeout_s"] = body.get("timeout_s") or WAIT_DEFAULT_S  # la table n'attend jamais plus que la passerelle
        result = await self.at_table(ctx, "claude_wait_for_event", body, timeout=float(body["timeout_s"]) + 20)
        session = await self.session(ctx)
        if isinstance(result.get("cursor"), int):
            self.turns[(ctx.operator_sub, session)] = result["cursor"]
        if self.review is not None:
            correction = self.review.correction(ctx.operator_sub, session)
            if correction:  # refus tardif de la relecture : à corriger dans la fiction, sans en parler
                result = result | {"review_correction": correction}
            if result.get("events"):  # Claude va narrer : faits lus maintenant, caches chauds à la relecture
                self.review.facts(ctx, session, self.call)
        return result

    async def current(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        return await self.at_table(ctx, "claude_current_state", {})

    async def summary(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        return await self.at_table(ctx, "claude_session_summary", {})

    async def my_tables(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        self.sessions.pop((ctx.campaign_ref, ctx.operator_sub), None)  # relu à chaque fois : une relève change le rôle
        items = await self.tables(ctx)
        return {"tables": [{k: i.get(k) for k in ("session_id", "status", "role", "idle_s", "connected")} for i in items]}

    async def send_note(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        """Note entre Claude MJ (CM-19) ; rejouée après une coupure, elle garde son opération et n'est envoyée qu'une fois."""
        session = await self.session(ctx)
        content = {"text": args["text"], "kind": args.get("kind", "note"), "speaker": args.get("speaker"),
                   "turn": self.turns.get((ctx.operator_sub, session))}
        operation = str(uuid5(NAMESPACE_URL, f"claude-note:{ctx.operator_sub}:{session}:{_digest(content)}"))
        body = {"operation_id": operation, "text": args["text"], "kind": content["kind"], "lang": ctx.lang}
        if args.get("speaker"):
            body["speaker"] = args["speaker"]
        return await self.at_table(ctx, "claude_send_note", body)

    async def narrate(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        session = await self.lead(ctx)
        replies, resolves = sorted(args.get("in_reply_to") or []), sorted(args.get("resolves") or [])
        turn = self.turns.get((ctx.operator_sub, session))
        content = {"text": args["text"], "speaker": args.get("speaker"), "in_reply_to": replies, "resolves": resolves,
                   "turn": turn}
        # Même narration rejouée (coupure, relance) : même opération, donc publiée et répondue une seule fois ; les mêmes
        # mots après un nouvel appel d'attente sont une nouvelle narration.
        operation = str(uuid5(NAMESPACE_URL, f"claude-narrate:{ctx.operator_sub}:{session}:{_digest(content)}"))
        text, report = args["text"], None
        if self.review is not None:  # garde-fous (lot 7) : relue avant de partir, refusée ou passages retirés
            text, report = await self.review.narrate(ctx, session, turn, args, self.call)
        body = {"operation_id": operation, "text": text, "lang": ctx.lang, "in_reply_to": replies, "resolves": resolves}
        if args.get("speaker"):
            body["speaker"] = args["speaker"]
        data = await self.at_table(ctx, "claude_narrate", body)
        return data | {"review": report} if report else data

    async def write_summary(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        session = await self.lead(ctx)
        operation = str(uuid5(NAMESPACE_URL, f"claude-summary:{ctx.operator_sub}:{session}:{_digest(args['text'])}"))
        return await self.at_table(ctx, "claude_write_summary", {"operation_id": operation, "text": args["text"], "lang": ctx.lang})

    async def request_roll(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        """CM-7 : Claude ne lance jamais les dés ; la table les tire (jet secret) ou le joueur visé les lance (jet demandé)."""
        session = await self.lead(ctx)
        secret = bool(args.get("secret"))
        # Jets en un clic (lot 3) : un jet de la fiche (check) prend le bonus de la fiche, l'expression n'est qu'un repli.
        expression = args.get("expression") or ("1d20" if args.get("check") and not secret else None)
        if not secret and not args.get("character_ref") or expression is None:
            raise PlayRefused("validation_error")
        body = {"kind": "secret" if secret else "requested", "expression": expression, "label": args.get("label", ""),
                "reason": args.get("reason", ""), "lang": ctx.lang}
        if args.get("difficulty") is not None:
            body["difficulty"] = args["difficulty"]
        if not secret:
            body["target"] = args["character_ref"]
            body |= {"check": args["check"]} if args.get("check") else {}
            body |= {"secret": True} if args.get("secret_request") else {}
        # Une demande identique encore ouverte (réponse perdue, relance) n'est jamais redemandée au joueur.
        for status in ("requested", "rolled"):
            listed = await self.call("list_hidden_rolls", {"session_id": session, "status": status})
            for item in listed.get("items", []):
                if not isinstance(item, dict):
                    continue
                # Un jet de la fiche est gardé avec le bonus de la fiche : comparer le jet demandé, pas l'expression.
                same_roll = (item.get("check") == body["check"] and bool(item.get("secret")) == bool(body.get("secret"))
                             if body.get("check") else item.get("expression") == body["expression"])
                if (item.get("author_kind") == "ai" and item.get("kind") == body["kind"]
                        and same_roll and item.get("label") == body["label"]
                        and item.get("difficulty") == body.get("difficulty")
                        and (secret or item.get("character_ref") == body["target"])):
                    return {"hidden_roll": item, "already_requested": True}
        data = await self.call("hidden_roll", {"session_id": session, "operation_id": str(uuid4()), **body})
        return {"hidden_roll": data, "already_requested": False}

    async def set_mode(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        session = await self.lead(ctx)
        mode = args["mode"]
        for attempt in range(2):
            state = await self.call("get_table_state", {"session_id": session})
            version = state.get("version")
            if type(version) is not int or version < 1:
                raise UpstreamUnavailable(reason="table_state_invalid")
            if state.get("mode") == mode:
                return {"mode": mode, "applied": False}
            operation = str(uuid5(NAMESPACE_URL, f"claude-mode:{ctx.operator_sub}:{session}:{mode}:{version}"))
            try:
                data = await self.call("set_mode", {"session_id": session, "operation_id": operation,
                                                    "expected_version": version, "mode": mode})
                return {"mode": data.get("mode", mode), "applied": True, "version": data.get("version")}
            except PlayRefused as refusal:
                if refusal.reason != "conflict" or attempt:
                    raise
        raise UpstreamUnavailable(reason="table_unavailable")

    async def command(self, ctx: PlayContext, tool: str, body: dict[str, Any], *, versioned: bool) -> dict[str, Any]:
        """États, zones et combat (CM-4) par les mêmes outils MCP que le MJ IA interne : la table et rpg-rules tirent les
        sauvegardes et décident des effets (CM-7). L'opération vient du membre, de la table, du tour et du contenu : rejouée
        après une coupure, la commande n'est appliquée qu'une fois ; une version périmée est relue une fois."""
        session = await self.lead(ctx)
        content = {"body": body, "turn": self.turns.get((ctx.operator_sub, session))}
        operation = str(uuid5(NAMESPACE_URL, f"claude-{tool}:{ctx.operator_sub}:{session}:{_digest(content)}"))
        args = {"session_id": session, "operation_id": operation, **body}
        if tool == "place_zone":  # le même gabarit rejoué garde son identifiant
            args["placement_id"] = str(uuid5(NAMESPACE_URL, f"claude-zone:{operation}"))
        for attempt in range(2 if versioned else 1):
            if versioned:
                version = (await self.call("get_table_state", {"session_id": session})).get("version")
                if type(version) is not int or version < 1:
                    raise UpstreamUnavailable(reason="table_state_invalid")
                args["expected_version"] = version
            try:
                return await self.call(tool, args, timeout=30.0)
            except PlayRefused as refusal:
                if refusal.reason != "conflict" or attempt or not versioned:
                    raise
        raise UpstreamUnavailable(reason="table_unavailable")

    async def pose_condition(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        body = {"target": args["target"], "condition": args["condition"], "visibility": args.get("visibility", "known"),
                "lang": ctx.lang}
        body |= {k: args[k] for k in ("source", "save", "label", "level") if k in args}
        return await self.command(ctx, "pose_condition", body, versioned=True)

    async def remove_condition(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        return await self.command(ctx, "remove_condition", {"token_id": args["token_id"], "instance": args["instance"],
                                                            "lang": ctx.lang}, versioned=True)

    async def place_zone(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        body = {"template": args["template"], "hidden": bool(args.get("hidden")), "lang": ctx.lang}
        body |= {k: args[k] for k in ("user", "spell", "slot_level", "range_feet", "label", "effect") if k in args}
        return await self.command(ctx, "place_zone", body, versioned=False)

    async def apply_zone(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        body = {"zone_id": args["zone_id"], "targets": list(args["targets"]),
                "confirm_consumption": bool(args.get("confirm_consumption")), "lang": ctx.lang}
        return await self.command(ctx, "apply_zone", body, versioned=True)

    async def end_zone(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        return await self.command(ctx, "end_zone", {"zone_id": args["zone_id"]}, versioned=False)

    async def reveal_zone(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        return await self.command(ctx, "reveal_zone", {"zone_id": args["zone_id"], "reason": args.get("reason", "revealed")},
                                  versioned=False)

    async def party_vision(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        """MV-29 : ce que perçoit chaque personnage sur la carte (lumière, créatures vues ou en silhouette, portes)."""
        return await self.call("get_party_vision", {"session_id": await self.session(ctx)})

    async def door(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        """Porte (lot 5) : ouvrir, fermer, verrouiller, révéler une porte secrète (update_door), ou l'ouvrir au nom d'un
        personnage adjacent, crocheter ou forcer (use_door : jet du moteur, difficulté cachée)."""
        if args.get("token_id"):
            if "door" in args or "discovered" in args:  # deux intentions : refusé plutôt qu'une moitié ignorée
                raise PlayRefused("validation_error")
            body = {"wall_id": args["wall_id"], "token_id": str(args["token_id"]).removeprefix("token/")}
            body |= {"method": args["method"]} if args.get("method") else {}
            return await self.command(ctx, "use_door", body, versioned=True)
        body = {"wall_id": args["wall_id"]} | {k: args[k] for k in ("door", "discovered") if k in args}
        if len(body) == 1:
            raise PlayRefused("validation_error")
        return await self.command(ctx, "update_door", body, versioned=True)

    async def point(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        """Dessin et pointeur, lot 3 (DP-10) : le signal du pointeur chez tous, sur un point (cases) ou au milieu d'une
        porte ; rien n'est gardé, donc pas d'opération. Le MJ principal seul : pointer, c'est parler à la table."""
        body: dict[str, Any] = {k: args[k] for k in ("x", "y", "wall_id") if k in args}
        if ("wall_id" in body) == ("x" in body or "y" in body) or ("x" in body) != ("y" in body):
            raise PlayRefused("validation_error")
        return await self.call("point_on_map", {"session_id": await self.lead(ctx), **body})

    async def drawings(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        """DP-11 : les dessins épinglés du groupe (forme, cases, auteur), jamais un éphémère ni un dessin privé du MJ."""
        return await self.call("get_pinned_drawings", {"session_id": await self.session(ctx)})

    async def market_stalls(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        """Butin et commerce (BU-19) : les étals dans la vue du MJ (stock caché montrable), sans la difficulté du
        marchandage : le compte du membre lit les résultats d'outils et la table résout elle-même le marchandage."""
        return _without_haggle_dc(await self.call("list_market_stalls", {"session_id": await self.session(ctx)}))

    async def market_open(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        """Le Claude MJ joue le marchand : ouvre l'étal d'un marchand préparé ou improvisé ; l'opération vient du tour et
        du contenu, un appel rejoué n'ouvre qu'un étal. Le MJ principal seul : le marchand parle à la table."""
        body: dict[str, Any] = {k: args[k] for k in ("element_id", "merchant", "seed") if args.get(k) is not None}
        if ("element_id" in body) == ("merchant" in body):
            raise PlayRefused("validation_error")
        return _without_haggle_dc(await self.command(ctx, "open_market_stall", body | {"lang": ctx.lang}, versioned=False))

    async def market_answer(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        """Le marchand répond : autre prix, refus, stock caché montré ou repris (une marchandise), ou rachat (un objet)."""
        body = {k: args[k] for k in ("line_id", "item_id", "price_cp", "refused", "hidden") if args.get(k) is not None}
        if ("line_id" in body) == ("item_id" in body) or not ({"price_cp", "refused", "hidden"} & body.keys()):
            raise PlayRefused("validation_error")
        return _without_haggle_dc(await self.call(
            "answer_market", {"session_id": await self.lead(ctx), "stall_id": _bare_stall(args["stall_id"]), **body}))

    async def market_close(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        return _without_haggle_dc(await self.call(
            "close_market_stall", {"session_id": await self.lead(ctx), "stall_id": _bare_stall(args["stall_id"])}))

    async def reveal_place(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        """Carte du monde, lot 4 (MO-12) : un lieu du codex entendu ou visité par le groupe ; la table relaie au codex et
        prévient les écrans. Le même état noté deux fois ne change rien."""
        session = await self.lead(ctx)
        return await self.call("set_place_knowledge", {"session_id": session, "location_id": args["location_id"],
                                                       "state": args["state"]}, timeout=30.0)

    async def token_altitude(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        """Hauteur et altitude, lot 1 (HA-4) : l'altitude d'un pion, corrigée par le MJ sans règle de déplacement."""
        return await self.command(ctx, "set_token_altitude", {"token_id": str(args["token_id"]).removeprefix("token/"),
                                                              "altitude_m": args["altitude_m"]}, versioned=True)

    async def music(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        """Pupitre d'ambiance (lot 2) : l'ambiance sonore ; la table refuse une ambiance verrouillée par le MJ."""
        return await self.command(ctx, "set_music_ambiance", {"ambiance": args["ambiance"]}, versioned=True)

    async def light(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        """Lumières (lot 4) : allumer ou éteindre (light_id de la carte, token_id d'un porteur), ou l'ambiance."""
        if "ambiance" in args:
            return await self.command(ctx, "set_ambiance", {"ambiance": args["ambiance"]}, versioned=True)
        if not isinstance(args.get("on"), bool):
            raise PlayRefused("validation_error")
        body = {"on": args["on"]}
        if args.get("light_id"):
            body["light_id"] = args["light_id"]
        elif args.get("token_id"):
            body["token_id"] = str(args["token_id"]).removeprefix("token/")
        else:
            raise PlayRefused("validation_error")
        return await self.command(ctx, "toggle_light", body, versioned=True)

    async def combat(self, ctx: PlayContext, args: dict[str, Any]) -> dict[str, Any]:
        """Combat lu sur la table avant chaque commande, comme le mode : démarrer sans combat en cours, finir le tour du pion
        actif (from_token_id), terminer un combat en cours ; sinon rien n'est envoyé (applied=false). L'opération vient de
        la version lue : deux tours de suite sont deux commandes, un tour rejoué après une réponse perdue n'en est aucune."""
        action = args["action"]
        if action == "start" and not args.get("token_ids") or action == "next" and not args.get("from_token_id"):
            raise PlayRefused("validation_error")
        session = await self.lead(ctx)
        tool = {"start": "start_combat", "next": "next_turn", "end": "end_combat"}[action]
        body = {"token_ids": list(args["token_ids"])} if action == "start" else {}
        for attempt in range(2):
            state = await self.call("get_table_state", {"session_id": session})
            version, fight = state.get("version"), state.get("combat")
            if type(version) is not int or version < 1:
                raise UpstreamUnavailable(reason="table_state_invalid")
            done = bool(fight) if action == "start" else not fight or (
                action == "next" and fight.get("active_token_id") != args["from_token_id"])
            if done:
                return {"applied": False, "combat": fight}
            operation = str(uuid5(NAMESPACE_URL, f"claude-{tool}:{ctx.operator_sub}:{session}:{version}"))
            try:
                data = await self.call(tool, {"session_id": session, "operation_id": operation, "expected_version": version,
                                              **body}, timeout=30.0)
                return {"applied": True, **data}
            except PlayRefused as refusal:
                if refusal.reason != "conflict" or attempt:
                    raise
        raise UpstreamUnavailable(reason="table_unavailable")

    def log(self, ctx: PlayContext, tool: str, arguments: dict[str, Any], code: str) -> None:
        """CM-12 : chaque lecture de Claude part aussi au journal de la console de l'hôte, sans retarder Claude."""
        text = json.dumps(arguments, ensure_ascii=False, sort_keys=True)[:300]
        code = code if code.replace("_", "").isalpha() and len(code) <= 60 else "error"

        async def send():
            try:
                session = await self.session(ctx)  # sans table confiée (préparation hors partie), rien à journaliser
                await self.call("claude_log_tool", {"session_id": session, "operator_sub": ctx.operator_sub,
                                                    "tool": tool, "arguments": text, "code": code}, timeout=5)
            except Exception:  # noqa: BLE001 - le journal ne bloque jamais le jeu
                log_event("claude.journal_failed", tool=tool)
        task = asyncio.ensure_future(send())
        _PENDING.add(task)
        task.add_done_callback(_PENDING.discard)


_PENDING: set[asyncio.Task] = set()

Handler = Callable[[ClaudeTable, PlayContext, dict[str, Any]], Awaitable[dict[str, Any]]]
HANDLERS: dict[str, Handler] = {
    "gm_wait_for_event": ClaudeTable.wait,
    "gm_current_state": ClaudeTable.current,
    "gm_session_summary": ClaudeTable.summary,
    "gm_narrate": ClaudeTable.narrate,
    "gm_request_roll": ClaudeTable.request_roll,
    "gm_set_mode": ClaudeTable.set_mode,
    "gm_write_summary": ClaudeTable.write_summary,
    "gm_my_tables": ClaudeTable.my_tables,
    "gm_send_note": ClaudeTable.send_note,
    "gm_pose_condition": ClaudeTable.pose_condition,
    "gm_remove_condition": ClaudeTable.remove_condition,
    "gm_place_zone": ClaudeTable.place_zone,
    "gm_apply_zone": ClaudeTable.apply_zone,
    "gm_end_zone": ClaudeTable.end_zone,
    "gm_reveal_zone": ClaudeTable.reveal_zone,
    "gm_combat": ClaudeTable.combat,
    "gm_party_vision": ClaudeTable.party_vision,
    "gm_door": ClaudeTable.door,
    "gm_light": ClaudeTable.light,
    "gm_token_altitude": ClaudeTable.token_altitude,
    "gm_reveal_place": ClaudeTable.reveal_place,
    "gm_point": ClaudeTable.point,
    "gm_drawings": ClaudeTable.drawings,
    "gm_music": ClaudeTable.music,
    "gm_market_stalls": ClaudeTable.market_stalls,
    "gm_market_open": ClaudeTable.market_open,
    "gm_market_answer": ClaudeTable.market_answer,
    "gm_market_close": ClaudeTable.market_close,
}


def refusal_payload(reason: str, request_id: str) -> dict[str, Any]:
    error = {"code": reason}
    if reason in HINTS:
        error["hint"] = HINTS[reason]
    return {"error": error, "request_id": request_id}
