"""Routes REST /api/v1 : sessions et tours (SSE). Autorisation : scope exact, rôle de campagne, appartenance courante."""

import asyncio
import contextlib
import secrets
import time
import uuid
from datetime import datetime
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictInt, model_validator
from sqlalchemy import func
from sqlmodel import Session, select

from rpg_gm_agents.agents.director import settle_job
from rpg_gm_agents.auth import Principal, require_member
from rpg_gm_agents.agents.architect import WorldDraft
from rpg_gm_agents.architect_service import ArchitectService
from rpg_gm_agents.consult import ConsultService
from rpg_gm_agents.db import GameSession, MediaRequest, Turn, utcnow
from rpg_gm_agents.demo import remember as remember_demo
from rpg_gm_agents.errors import Conflict, Forbidden, GMError, NotFound, UpstreamUnavailable, ValidationFailed
from rpg_gm_agents.mcp_clients.tokens import unverified_claims
from rpg_gm_agents.logging_utils import bind, log_event
from rpg_gm_agents.mcp_clients.registry import ENGINE, CallContext
from rpg_gm_agents.refs import UNIVERSE_REF_MAX, normalize_universe_ref
from rpg_gm_agents.services import Services
from rpg_gm_agents.studio_assistant import AssistantBody, StudioAssistant, codex_user
from rpg_gm_agents.api.errors import request_id_var
from rpg_gm_agents.table_dice import TableLink
from rpg_gm_agents.table_bridge import TableBridge, BridgeSessionReceipt, BridgeTurn, RosterState, fingerprint
from sqlalchemy.exc import IntegrityError
from rpg_gm_agents.turns import StoredEvent, TurnRequest, character_id

MAX_OPEN_SESSIONS = 5
# Signe de vie du flux d'un tour : bien sous le délai de lecture de la table (15 s), qu'un appel au modèle dépasse.
KEEPALIVE_SECONDS = 5
CAMPAIGN = r"^campaign/[a-z0-9]+(?:[_-][a-z0-9]+)*$"
EDITION = r"^[a-z0-9][a-z0-9._-]{0,63}$"
SCENARIO_REF = r"^(?:codex:)?scenario/[A-Za-z0-9][A-Za-z0-9_.:-]{0,150}$"
CHAR_REF = r"^(?:characters:)?character/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"


# `codex:universe/<slug>` (forme stockée et renvoyée) ; `universe/<slug>` accepté temporairement et normalisé.
UniverseRef = Annotated[str, Field(max_length=UNIVERSE_REF_MAX), AfterValidator(normalize_universe_ref)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SessionCreate(Strict):
    subject_sub: Optional[str] = Field(default=None,max_length=100)
    operation_id: Optional[uuid.UUID] = None
    table_session_id: Optional[uuid.UUID] = None
    campaign_ref: str = Field(pattern=CAMPAIGN)
    universe_ref: UniverseRef
    edition_id: str = Field(pattern=EDITION)
    lang: Literal["en", "fr"] = "en"
    character_refs: list[str] = Field(min_length=1, max_length=12)
    budget_tokens: Optional[int] = Field(default=None, ge=1000)
    budget_eur: Optional[float] = Field(default=None, gt=0)
    seed: Optional[str] = Field(default=None, min_length=1, max_length=64)  # mode évaluation (dev) seulement


class CampaignModelPut(Strict):
    model_id: Optional[str] = Field(max_length=160)
    expected_version: StrictInt = Field(ge=0)


class LaunchCheckIn(Strict):
    scenario_ref: str = Field(pattern=r"^(codex:)?scenario/[a-z0-9]+(?:[_-][a-z0-9]+)*$", max_length=120)
    lang: Literal["en", "fr"] = "fr"


class SessionOut(Strict):
    roster_revision: Optional[int] = None
    table_session_id: Optional[str] = None
    id: str
    campaign_ref: str
    universe_ref: str
    edition_id: str
    lang: str
    status: str
    character_refs: list[str]
    budget_tokens: int
    budget_eur: float
    spent_tokens: Optional[int]  # réservé au MJ (un joueur ne voit pas la dépense hors tour)
    spent_eur: Optional[float]
    created_at: datetime
    closed_at: Optional[datetime]
    suspended: bool = False


class Actor(Strict):
    character_ref: str = Field(pattern=CHAR_REF)
    name: str = Field(min_length=1, max_length=60)


class TurnBody(Strict):
    subject_sub: Optional[str] = Field(default=None,max_length=100)
    actor: Actor
    text: str = Field(min_length=1, max_length=2000)
    lang: Optional[Literal["en", "fr"]] = None
    mode: Literal["ai_gm", "human_gm"] = "ai_gm"
    operation_id: uuid.UUID
    # Posé par la table quand un joueur a lancé un jet demandé par le MJ IA : le tour narre l'issue (jets cachés, IA-3).
    # Garde-fous (GF-12, GF-13) : `correction` reprend la dernière narration ; `correction_forced` quand l'hôte tranche.
    # `range_request` (CDC Mesure des distances, MD-14) : un joueur demande une exception de portée, le MJ IA la tranche.
    # `travel_route` (CDC Carte du monde, MO-7) : un joueur propose un itinéraire, le MJ IA le valide ou le refuse.
    trigger: Optional[Literal["hidden_roll", "correction", "correction_forced", "range_request", "travel_route"]] = None
    # Carte X jouée depuis le tour précédent (GF-9) : posée par la table, sans auteur.
    x_card: bool = False
    range_request_id: Optional[str] = Field(default=None, pattern=r"^range-request/[0-9a-f-]{36}$")
    route_id: Optional[str] = Field(default=None, pattern=r"^route/[0-9a-f-]{36}$")

    @model_validator(mode="after")
    def range_request(self):
        if (self.trigger == "range_request") != (self.range_request_id is not None):
            raise ValueError("A range_request turn names its request, and only it does")
        if (self.trigger == "travel_route") != (self.route_id is not None):
            raise ValueError("A travel_route turn names its route, and only it does")
        return self


class MediaOut(Strict):
    job_id: str
    turn_id: str
    kind: str
    status: str
    asset_ids: list[str]
    error_code: Optional[str]
    created_at: datetime


class MediaPage(Strict):
    items: list[MediaOut]
    total: int
    limit: int
    offset: int


class ConsultBase(Strict):
    subject_sub: Optional[str] = Field(default=None,max_length=100)
    operation_id: Optional[uuid.UUID] = None
    session_id: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=2000)
    lang: Optional[Literal["en", "fr"]] = None


class ConsultArbiter(ConsultBase):
    actor_ref: str = Field(pattern=CHAR_REF)


class ConsultNarrator(ConsultBase):
    scene_context: str = Field(default="", max_length=1500)


class GenerateBody(Strict):
    campaign_ref: str = Field(pattern=CAMPAIGN)
    universe_ref: UniverseRef
    edition_id: str = Field(pattern=EDITION)
    instruction: str = Field(min_length=3, max_length=2000)
    lang: Literal["en", "fr"] = "en"
    size: Literal["small", "medium"] = "small"


class PublishBody(Strict):
    confirm_reviewed: bool  # l'humain atteste avoir relu le brouillon
    draft_hash: str = Field(min_length=8, max_length=64)  # empreinte du brouillon relu (GET/PUT) : liée au contenu publié


class TurnSummary(Strict):
    id: str
    seq: int
    status: str
    intent: Optional[str]
    created_at: datetime


class TurnPage(Strict):
    items: list[TurnSummary]
    total: int
    limit: int
    offset: int


def session_out(g: GameSession, role: str = "gm") -> SessionOut:
    """Sérialisation explicite : la graine des dés n'est jamais exposée."""
    return SessionOut(id=g.id, campaign_ref=g.campaign_ref, universe_ref=g.universe_ref, edition_id=g.edition_id,
                      lang=g.lang, status=g.status, character_refs=[f"characters:character/{c}" for c in g.character_ids],
                      budget_tokens=g.budget_tokens, budget_eur=g.budget_eur,
                      spent_tokens=g.spent_tokens if role == "gm" else None, spent_eur=g.spent_eur if role == "gm" else None, created_at=g.created_at, closed_at=g.closed_at)


def build_router(svc: Services) -> APIRouter:
    r = APIRouter(prefix="/api/v1")
    refreshed: dict[str, float] = {}
    bridge = TableBridge(svc)
    svc.bridge = bridge

    async def principal(request: Request) -> Principal:
        p = await svc.auth.principal(request)
        if not p.is_user:
            bridge.machine(p)
            allowed = {'/api/v1/sessions','/api/v1/table-sessions/{table_session_id}',
                '/api/v1/sessions/{session_id}','/api/v1/sessions/{session_id}/turns',
                '/api/v1/sessions/{session_id}/turns/{turn_id}',
                '/api/v1/sessions/{session_id}/turn-operations/{operation_id}',
                '/api/v1/sessions/{session_id}/turns/{turn_id}/cancel',
                '/api/v1/sessions/{session_id}/turns/{turn_id}/rewind',
                '/api/v1/sessions/{session_id}/roster','/api/v1/sessions/{session_id}/roster/sync',
                '/api/v1/sessions/{session_id}/suspend','/api/v1/sessions/{session_id}/resume',
                '/api/v1/sessions/{session_id}/provider-relief',
                '/api/v1/sessions/{session_id}/memory','/api/v1/sessions/{session_id}/memory/scene-end',
                '/api/v1/sessions/{session_id}/recap','/api/v1/campaigns/{campaign_id}/recap',
                '/api/v1/hub-sessions/{hub_session_id}/memory/scene-end',
                '/api/v1/consult/arbiter','/api/v1/consult/narrator','/api/v1/consult/scene'}
            if request.scope['route'].path not in allowed:
                raise Forbidden('A user identity is required')
        return p

    P = Annotated[Principal, Depends(principal)]

    async def model_campaign(campaign_id: uuid.UUID, p: Principal, scope: str) -> str:
        if not p.is_user:
            raise Forbidden('A user identity is required')
        p.require_scope(scope)
        ref = 'campaign/' + str(campaign_id)
        await require_member(p, ref, svc.membership, need_gm=True)
        return ref

    @r.get('/campaigns/{campaign_id}/model')
    async def campaign_model(campaign_id: uuid.UUID, p: P):
        from rpg_gm_agents.model_selection import choice_output
        ref = await model_campaign(campaign_id, p, 'gm-agents:read')
        with Session(svc.engine) as db:
            return choice_output(db, svc.settings, ref)

    @r.put('/campaigns/{campaign_id}/model')
    async def campaign_model_put(campaign_id: uuid.UUID, body: CampaignModelPut, p: P):
        from rpg_gm_agents.model_selection import set_choice
        ref = await model_campaign(campaign_id, p, 'gm-agents:write')
        return set_choice(svc.engine, svc.settings, ref, body.model_id, body.expected_version)

    @r.post('/campaigns/{campaign_id}/launch-check')
    async def launch_check(campaign_id: uuid.UUID, body: LaunchCheckIn, p: P):
        """Garde-fous GF-6/GF-7 : avant de lancer un scénario, le MJ de la campagne (l'hôte, via le hub) apprend quels
        thèmes sensibles heurtent la ligne d'un joueur, sans savoir de qui. Jamais bloquant : `unavailable` en panne.
        Scope `gm-agents:launch_check`, signé par le seul hub (jamais par /auth/token) : appelé directement par l'hôte
        après chaque arrivée, le contrôle désignerait le joueur qui vient d'arriver."""
        ref = await model_campaign(campaign_id, p, 'gm-agents:launch_check')
        ctx = CallContext(view='gm', campaign_ref=ref, lang=body.lang)
        try:
            campaign = await svc.registry.call(ENGINE, 'get_campaign', {}, ctx)
        except Exception:  # noqa: BLE001
            campaign = None  # hub injoignable : « indisponible », jamais une erreur qui bloquerait le lancement
        if campaign is None or not campaign.ok or not isinstance(campaign.data, dict) or not campaign.data.get('universe_ref'):
            log_event('safety.launch_check', reason='campaign_unavailable', ok=False)
            return {'status': 'unavailable', 'warnings': [], 'free_text': 'unchecked'}
        ctx.universe_ref, ctx.edition_id = campaign.data['universe_ref'], campaign.data.get('edition_id')
        return await svc.turns.safety.launch_check(ctx, body.scenario_ref.removeprefix('codex:'))

    # ---------- journal de campagne en PDF (CDC Exports PDF, lot 2) : textes de la version demandée, pour le hub ----------
    class JournalChapterIn(Strict):
        session_ref: str = Field(pattern=r"^session/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
        title: str = Field(min_length=1, max_length=200)
        summary: Optional[str] = Field(default=None, max_length=4000)  # résumé MJ : version MJ seulement

    class JournalEntryIn(Strict):
        name: str = Field(min_length=1, max_length=200)
        text: str = Field(default="", max_length=4000)

    class JournalTextsIn(Strict):
        version: Literal["players", "gm"]
        lang: Literal["fr", "en"]
        chapters: list[JournalChapterIn] = Field(max_length=200)
        npcs: list[JournalEntryIn] = Field(default_factory=list, max_length=200)  # version MJ seulement
        places: list[JournalEntryIn] = Field(default_factory=list, max_length=200)  # version MJ seulement

    @r.post('/campaigns/{campaign_id}/journal-texts')
    async def journal_texts(campaign_id: uuid.UUID, body: JournalTextsIn, p: P):
        """Introduction, résumés joueurs et liaisons du journal (docs/campaign-journal.md). Scope `gm-agents:journal`,
        signé par le seul hub au nom du membre qui exporte. Version MJ : MJ courant seulement (403 sinon). Version
        joueurs : tout membre ; le hub n'y envoie aucun texte (422), elle n'est rédigée qu'à partir de la vue joueurs."""
        if not p.is_user:
            raise Forbidden('A user identity is required')
        p.require_scope('gm-agents:journal')
        ref = 'campaign/' + str(campaign_id)
        await require_member(p, ref, svc.membership, need_gm=body.version == 'gm')
        if body.version == 'players' and (body.npcs or body.places or any(c.summary is not None for c in body.chapters)):
            raise ValidationFailed('The players version takes no text from the caller', reason='players_material_refused')
        if len({c.session_ref for c in body.chapters}) != len(body.chapters):
            raise ValidationFailed('Duplicate chapter', reason='duplicate_chapter')
        return await svc.campaign_journal.texts(ref, version=body.version, lang=body.lang,
                                                chapters=[c.model_dump() for c in body.chapters],
                                                npcs=[e.model_dump() for e in body.npcs],
                                                places=[e.model_dump() for e in body.places])

    def load(session_id: str) -> GameSession:
        bind(session_id=session_id)
        with Session(svc.engine) as s:
            g = s.get(GameSession, session_id)
            if g is None:
                raise NotFound("Not found")
            s.expunge(g)
            return g

    def output(g, role='gm'):
        link = svc.table.linked(g.id)
        from rpg_gm_agents.db import suspended
        with Session(svc.engine) as s:
            paused = suspended(s, g.id)
        return session_out(g, role).model_copy(update={'table_session_id': link.table_session_id if link else None,
            'suspended': paused,
            'roster_revision':bridge.roster_revision(g.id) if role=='gm' and link else None})

    async def delegated(game,p,subject_sub,**kwargs):
        link=bridge.link(game.id)
        authority=await bridge.authorize(p,link.table_session_id,subject_sub,**kwargs)
        bridge.verify_binding(game,authority)
        remember_demo(svc.engine,authority.context)  # partie de démo du hub (CDC Parcours, lot 4)
        return authority

    async def create_delegated(body,p):
        if body.table_session_id is None or body.operation_id is None or body.seed is not None:
            raise ValidationFailed('A table UUID and operation_id are required; fixed seeds are forbidden')
        # Partie lancée à la volée par le hub (lot 3) : jetons machine en cache émis avant l'autorisation de la campagne.
        forget=getattr(svc.tokens,'forget_without',None)
        if forget is not None:
            forget(body.campaign_ref)
        authority=await bridge.authorize(p,str(body.table_session_id),body.subject_sub,need_gm=True)
        hashed=fingerprint({'body':body.model_dump(mode='json'),'authority':authority.stamp})
        with Session(svc.engine) as db:
            receipt=db.get(BridgeSessionReceipt,str(body.operation_id))
            if receipt:
                if receipt.fingerprint!=hashed or receipt.subject_sub!=authority.subject_sub:
                    raise Conflict('Creation operation changed')
                return output(load(receipt.session_id))
        context=authority.context
        remember_demo(svc.engine,context)
        if (body.campaign_ref!=context['campaign_ref'] or body.universe_ref!=normalize_universe_ref(context['universe_ref'])
                or body.edition_id!=context['edition_id'] or set(body.character_refs)!=set(authority.owners)
                or len(body.character_refs)!=len(set(body.character_refs))):
            raise ValidationFailed('Creation differs from the current table roster or context')
        await svc.table.verify_link(str(body.table_session_id),body.campaign_ref,body.universe_ref,body.edition_id)
        names={}
        for ref in body.character_refs:
            owner=await bridge.authorize(p,str(body.table_session_id),body.subject_sub,need_gm=True,
                actor_ref=ref,expected=authority.stamp)
            names[ref.split('/')[-1]]=owner.name
        limit=svc.settings.limits
        g=GameSession(campaign_ref=body.campaign_ref,universe_ref=body.universe_ref,edition_id=body.edition_id,
            owner_sub=authority.subject_sub,lang=body.lang,character_ids=list(names),character_names=names,
            budget_tokens=min(body.budget_tokens or limit.max_tokens_per_session,limit.max_tokens_per_session),
            budget_eur=min(body.budget_eur or limit.max_eur_per_session,limit.max_eur_per_session))
        with Session(svc.engine) as db:
            if svc.engine.dialect.name=='sqlite':
                db.connection().exec_driver_sql('BEGIN IMMEDIATE')
            receipt=db.get(BridgeSessionReceipt,str(body.operation_id))
            if receipt:
                if receipt.fingerprint!=hashed:
                    raise Conflict('Creation operation changed')
                return output(load(receipt.session_id))
            count=db.exec(select(func.count()).select_from(GameSession).where(
                GameSession.campaign_ref==g.campaign_ref,GameSession.status=='open')).one()
            if count>=MAX_OPEN_SESSIONS:
                raise Conflict('Too many open sessions')
            db.add(g);db.flush()
            db.add(TableLink(session_id=g.id,table_session_id=str(body.table_session_id),campaign_ref=g.campaign_ref))
            db.add(RosterState(session_id=g.id))
            db.add(BridgeSessionReceipt(operation_id=str(body.operation_id),subject_sub=authority.subject_sub,
                fingerprint=hashed,session_id=g.id))
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                raise Conflict('Table is already bound') from None
            db.refresh(g);db.expunge(g)
        return output(g)

    @r.get('/table-sessions/{table_session_id}',response_model=SessionOut)
    async def lookup_table_session(table_session_id:uuid.UUID,p:P,subject_sub:str|None=None):
        authority=await bridge.authorize(p,str(table_session_id),subject_sub)
        with Session(svc.engine) as db:
            link=db.exec(select(TableLink).where(TableLink.table_session_id==str(table_session_id))).first()
            if link is None:
                raise NotFound('Not found')
        game=load(link.session_id)
        bridge.verify_binding(game,authority)
        return output(game,authority.role)

    @r.post("/sessions", response_model=SessionOut, status_code=201)
    async def create_session(body: SessionCreate, p: P):
        if not p.is_user or body.table_session_id and body.operation_id:
            return await create_delegated(body,p)
        if body.subject_sub is not None:
            raise Forbidden('Delegation requires the table identity')
        p.require_scope("gm-agents:run" if body.table_session_id else "gm-agents:turn")
        if body.seed is not None and svc.settings.env != "dev":
            raise Forbidden("A fixed seed is only allowed in development")
        if body.table_session_id is None and svc.settings.env == "production":
            raise ValidationFailed("A table binding is required for play")
        await require_member(p, body.campaign_ref, svc.membership, need_gm=True)
        if body.table_session_id:
            await svc.table.verify_link(str(body.table_session_id), body.campaign_ref, body.universe_ref, body.edition_id)
        ids = []
        for ref in body.character_refs:
            cid = character_id(ref)
            if cid is None or cid in ids:
                raise ValidationFailed("Invalid or duplicate character_refs")
            ids.append(cid)
        names = {}
        ctx = CallContext(view="gm", campaign_ref=body.campaign_ref, universe_ref=body.universe_ref,
                          edition_id=body.edition_id, lang=body.lang, character_ids=frozenset(ids))
        for cid in ids:  # le PJ existe, est lisible par le service et appartient bien à cette campagne
            res = await svc.registry.call(ENGINE, "get_character", {"ident": cid}, ctx)
            if not res.ok:
                raise NotFound("Not found")
            if res.data.get("campaign_ref") != body.campaign_ref:  # égalité stricte : PJ sans campagne refusé
                raise ValidationFailed("A character must belong to the session campaign")
            names[cid] = str(res.data.get("name") or "Character")[:60]
        with Session(svc.engine) as s:
            open_count = s.exec(select(func.count()).select_from(GameSession).where(
                GameSession.campaign_ref == body.campaign_ref, GameSession.status == "open")).one()
        if open_count >= MAX_OPEN_SESSIONS:  # borne le budget cumulé qu'un MJ peut engager
            raise Conflict("Too many open sessions for this campaign", reason="too_many_sessions")
        lim = svc.settings.limits
        if body.seed is not None and svc.settings.env != "dev":
            raise Forbidden("A fixed seed is only allowed in development")
        g = GameSession(campaign_ref=body.campaign_ref, universe_ref=body.universe_ref, edition_id=body.edition_id,
                        owner_sub=p.sub, lang=body.lang, character_ids=ids, character_names=names,
                        budget_tokens=min(body.budget_tokens or lim.max_tokens_per_session, lim.max_tokens_per_session),
                        budget_eur=min(body.budget_eur or lim.max_eur_per_session, lim.max_eur_per_session))
        if body.seed is not None:
            g.seed = body.seed
        with Session(svc.engine) as s:
            s.add(g)
            s.flush()
            if body.table_session_id:
                s.add(TableLink(session_id=g.id, table_session_id=str(body.table_session_id), campaign_ref=g.campaign_ref))
                s.add(RosterState(session_id=g.id))
            try:
                s.commit()
            except IntegrityError:
                s.rollback()
                raise Conflict('Table is already bound') from None
            s.refresh(g)
            return output(g)

    @r.get("/sessions/{session_id}", response_model=SessionOut)
    async def get_session(session_id: str, p: P, subject_sub: str | None = None):
        p.require_scope("gm-agents:run" if svc.table.linked(session_id) else "gm-agents:turn")
        g = load(session_id)
        if svc.table.linked(session_id):
            authority=await delegated(g,p,subject_sub)
            return output(g,authority.role)
        if subject_sub is not None:
            raise Forbidden('Delegation requires the table identity')
        role = await require_member(p, g.campaign_ref, svc.membership, live=False)
        return output(g, role)

    class SuspensionBody(Strict):
        operation_id: uuid.UUID
        subject_sub: str | None = Field(default=None, max_length=100)

    async def suspension(session_id, body, p, value):
        """Suspendre / reprendre le MJ IA (console de l'hôte, H-5) : MJ de la campagne seulement, par la table liée
        (identité de l'hôte déléguée) ou directement. Les tours en cours ne sont pas touchés (la table les annule)."""
        p.require_scope("gm-agents:run" if svc.table.linked(session_id) else "gm-agents:turn")
        g = load(session_id)
        if svc.table.linked(session_id):
            authority = await delegated(g, p, body.subject_sub, need_gm=True)
            subject = authority.subject_sub
        else:
            if body.subject_sub is not None:
                raise Forbidden('Delegation requires the table identity')
            await require_member(p, g.campaign_ref, svc.membership, need_gm=True)
            subject = p.sub
        from rpg_gm_agents.db import SessionSuspension, SuspensionReceipt
        operation = str(body.operation_id)
        with Session(svc.engine) as s:
            if svc.engine.dialect.name == 'sqlite': s.connection().exec_driver_sql('BEGIN IMMEDIATE')
            receipt = s.get(SuspensionReceipt, (session_id, operation))
            if receipt is not None:
                if receipt.suspended != value:
                    raise Conflict('operation_id reused with a different request', reason='operation_conflict')
            else:
                row = s.get(SessionSuspension, session_id) or SessionSuspension(session_id=session_id, updated_by=subject,
                                                                                operation_id=operation)
                row.suspended, row.updated_by, row.operation_id, row.updated_at = value, subject, operation, utcnow()
                s.add_all([row, SuspensionReceipt(session_id=session_id, operation_id=operation, suspended=value)])
                s.commit()
                router = getattr(svc.llm, "router", None)
                if not value and router is not None:
                    await router.reset(session_id)  # relève (lot 4) : l'hôte relance le MJ IA après lui avoir repris la main
        return output(load(session_id))

    @r.post("/sessions/{session_id}/suspend", response_model=SessionOut)
    async def suspend_session(session_id: str, body: SuspensionBody, p: P):
        return await suspension(session_id, body, p, True)

    @r.post("/sessions/{session_id}/resume", response_model=SessionOut)
    async def resume_session(session_id: str, body: SuspensionBody, p: P):
        return await suspension(session_id, body, p, False)

    @r.post("/sessions/{session_id}/provider-relief")
    async def host_provider_relief(session_id: str, body: SuspensionBody, p: P):
        """« Passer à la relève » (Messages d'erreur guidés, lot 1, ME-5) : l'hôte relève le fournisseur courant de la
        partie, par la table liée (identité déléguée) ou directement ; même garde que la suspension. 409
        `relief_unavailable` sans chaîne de fournisseurs (partie jouée avec le fournisseur du serveur)."""
        p.require_scope("gm-agents:run" if svc.table.linked(session_id) else "gm-agents:turn")
        g = load(session_id)
        if svc.table.linked(session_id):
            await delegated(g, p, body.subject_sub, need_gm=True)
        else:
            if body.subject_sub is not None:
                raise Forbidden('Delegation requires the table identity')
            await require_member(p, g.campaign_ref, svc.membership, need_gm=True)
        router = getattr(svc.llm, "router", None)
        outcome = await router.relieve_on_request(session_id, str(body.operation_id)) if router is not None else None
        if outcome is None:
            raise Conflict("No provider relief for this game", reason="relief_unavailable")
        return {"outcome": outcome}

    @r.post("/sessions/{session_id}/close", response_model=SessionOut)
    async def close_session(session_id: str, p: P):
        p.require_scope("gm-agents:run" if svc.table.linked(session_id) else "gm-agents:turn")
        g = load(session_id)
        await require_member(p, g.campaign_ref, svc.membership, need_gm=True)
        with Session(svc.engine) as s:
            row = s.get(GameSession, session_id)
            if row.status == "open":
                row.status, row.closed_at = "closed", utcnow()
                s.add(row)
                s.commit()
            s.refresh(row)
        if svc.campaign_memory is not None:
            svc.campaign_memory.session_end(session_id)  # fin de séance : relevé final en tâche de fond (MC-4)
        return session_out(row)

    # ---------- mémoire de campagne (CDC mémoire, lot 1) : relevé automatique, état réservé au MJ ----------
    class SceneEndBody(Strict):
        # Scène qui se termine (origine des entrées) et suivante : `scene/<slug>` du codex, ou titre de scène de la table.
        scene_ref: Optional[str] = Field(default=None, min_length=1, max_length=200)
        next_scene_ref: Optional[str] = Field(default=None, min_length=1, max_length=200)
        scenario_ref: Optional[str] = Field(default=None, pattern=SCENARIO_REF)
        subject_sub: Optional[str] = Field(default=None, max_length=100)

    async def memory_gm(session_id: str, p: Principal, subject_sub: str | None) -> GameSession:
        p.require_scope("gm-agents:run" if svc.table.linked(session_id) else "gm-agents:turn")
        g = load(session_id)
        if not p.is_user and svc.table.linked(session_id):
            await delegated(g, p, subject_sub, need_gm=True)  # la table, pour l'hôte MJ de la partie
        else:
            if subject_sub is not None:
                raise Forbidden('Delegation requires the table identity')
            await require_member(p, g.campaign_ref, svc.membership, need_gm=True)  # comme la clôture de session
        return g

    @r.get("/sessions/{session_id}/memory")
    async def memory_status(session_id: str, p: P, subject_sub: str | None = None):
        await memory_gm(session_id, p, subject_sub)
        return svc.campaign_memory.status(session_id)

    @r.post("/sessions/{session_id}/memory/scene-end", status_code=202)
    async def memory_scene_end(session_id: str, body: SceneEndBody, p: P):
        """Fin de scène annoncée par la table ou le MJ : relevé du lot en tâche de fond ; la réponse n'attend pas l'IA."""
        await memory_gm(session_id, p, body.subject_sub)
        scheduled = svc.campaign_memory.scene_end(session_id, scene_ref=body.scene_ref, scenario_ref=body.scenario_ref,
                                                  next_scene_ref=body.next_scene_ref)
        return {**svc.campaign_memory.status(session_id), "scheduled": scheduled}

    class JournalSceneBody(Strict):
        scene_ref: Optional[str] = Field(default=None, min_length=1, max_length=200)
        next_scene_ref: Optional[str] = Field(default=None, min_length=1, max_length=200)
        scenario_ref: Optional[str] = Field(default=None, pattern=SCENARIO_REF)
        lang: Optional[Literal["fr", "en"]] = None

    @r.post("/hub-sessions/{hub_session_id}/memory/scene-end", status_code=202)
    async def journal_scene_end(hub_session_id: uuid.UUID, body: JournalSceneBody, p: P):
        """MJ humain (pas de session de MJ IA) : la table annonce la séance du hub, puis chaque fin de scène. La mémoire
        est relevée dans le journal du hub, en tâche de fond ; la réponse n'attend pas l'IA."""
        if p.is_user:
            raise Forbidden('The table identity is required')
        bridge.credentials(p)
        ident = str(hub_session_id)
        data = await bridge.context(ident)
        await require_member(p, data['campaign_ref'], svc.membership, need_gm=True)  # la table, allouée MJ
        if data.get('gm_type') != 'human':
            raise Conflict('An AI GM session records its own transcript', reason='ai_gm_session')
        svc.campaign_memory.register(ident, data, body.lang)
        scheduled = svc.campaign_memory.scene_end(ident, scene_ref=body.scene_ref, scenario_ref=body.scenario_ref,
                                                  next_scene_ref=body.next_scene_ref)
        return {**svc.campaign_memory.status(ident), "scheduled": scheduled}

    # ---------- résumé joueurs (CDC mémoire, lot 2) : lu en début de séance, consultable par tous les membres ----------
    def recap_out(row) -> dict:
        if row is None:
            raise NotFound("No recap yet")
        return {"campaign_ref": row.campaign_ref, "session_ref": f"session/{row.hub_session_id}" if row.hub_session_id else None,
                "lang": row.lang, "text": row.text, "created_at": row.created_at}

    @r.get("/sessions/{session_id}/recap")
    async def session_recap(session_id: str, p: P, subject_sub: str | None = None):
        """« Précédemment dans la campagne… » pour cette séance : résumé joueurs de la séance close précédente. Joueurs et
        MJ ; jamais la mémoire complète (MC-8)."""
        p.require_scope("gm-agents:turn" if p.is_user else "gm-agents:run")
        g = load(session_id)
        if not p.is_user and svc.table.linked(session_id):
            await delegated(g, p, subject_sub)  # la table, pour le membre qui regarde (joueur ou MJ)
        else:
            if subject_sub is not None:
                raise Forbidden('Delegation requires the table identity')
            await require_member(p, g.campaign_ref, svc.membership)
        return recap_out(svc.campaign_memory.recap_for(g.campaign_ref, before=session_id))

    @r.get("/campaigns/{campaign_id}/recap")
    async def campaign_recap(campaign_id: uuid.UUID, p: P, subject_sub: str | None = None):
        """Dernier résumé joueurs de la campagne, pour un membre : table d'un MJ humain (pas de session de MJ IA liée),
        pour le membre `subject_sub`, ou utilisateur membre."""
        ref = 'campaign/' + str(campaign_id)
        if not p.is_user:
            bridge.credentials(p)
            await require_member(p, ref, svc.membership, need_gm=True)  # la table, allouée MJ de la campagne
            if not isinstance(subject_sub, str) or await svc.membership.role(subject_sub, ref) is None:
                raise NotFound("Not found")
        else:
            if subject_sub is not None:
                raise Forbidden('Delegation requires the table identity')
            p.require_scope("gm-agents:turn")
            await require_member(p, ref, svc.membership)
        return recap_out(svc.campaign_memory.recap_for(ref))

    class RosterSyncBody(Strict):
        operation_id:uuid.UUID
        expected_roster_revision:StrictInt=Field(ge=1)
        subject_sub:str|None=Field(default=None,max_length=100)

    @r.get('/sessions/{session_id}/roster')
    async def get_roster(session_id:str,p:P,subject_sub:str|None=None):
        game=load(session_id)
        authority=await delegated(game,p,subject_sub,need_gm=True)
        return {'session_id':game.id,'table_session_id':bridge.link(game.id).table_session_id,
            'roster_revision':bridge.roster_revision(game.id),
            'character_refs':['characters:character/'+ident for ident in game.character_ids],
            'roster_changed':set('characters:character/'+ident for ident in game.character_ids)!=set(authority.owners)}

    @r.post('/sessions/{session_id}/roster/sync')
    async def synchronize_roster(session_id:str,body:RosterSyncBody,p:P):
        game=load(session_id)
        return await bridge.sync_roster(game,p,body.subject_sub,body.operation_id,body.expected_roster_revision)

    async def owns(p: Principal, cid: str, user_token: str | None, request_id: str) -> bool:
        backend = svc.registry.backend("characters")
        if backend is None or not user_token:
            return False
        try:
            if unverified_claims(user_token).get("sub") != p.sub:  # le jeton characters doit être celui du même utilisateur
                return False
        except GMError:
            return False
        res = await backend.call("get_character", {"ident": cid}, token=user_token, request_id=request_id)
        return res.ok and ("derived" in res.data or "state" in res.data)  # vue complète = propriétaire (ou MJ)

    def turn_output(session_id,turn_id,role):
        events=svc.turns.events(session_id,turn_id,role)
        with Session(svc.engine) as db:
            turn=db.get(Turn,turn_id)
            status=turn.status
        return {'turn_id':turn_id,'status':status,'events':[
            {'seq':event.seq,'event':event.event,'visibility':event.visibility,'data':event.data} for event in events]}

    @r.get('/sessions/{session_id}/turn-operations/{operation_id}')
    async def lookup_turn_operation(session_id:str,operation_id:uuid.UUID,p:P,subject_sub:str|None=None):
        game=load(session_id)
        if svc.table.linked(session_id):
            authority=await delegated(game,p,subject_sub)
            role="gm" if not p.is_user else authority.role  # la table liée reçoit tout le tour (voir post_turn)
        else:
            if not p.is_user: raise Forbidden('A linked table is required')
            p.require_scope('gm-agents:turn')
            role=await require_member(p,game.campaign_ref,svc.membership)
        with Session(svc.engine) as db:
            turn=db.exec(select(Turn).where(Turn.session_id==session_id,Turn.operation_id==str(operation_id))).first()
            if turn is None: raise NotFound('Not found')
        return turn_output(session_id,turn.id,role)

    class CancelBody(Strict):
        operation_id:uuid.UUID
        subject_sub:str|None=Field(default=None,max_length=100)

    @r.post('/sessions/{session_id}/turns/{turn_id}/rewind')
    async def rewind_turn(session_id:str,turn_id:str,body:CancelBody,p:P):
        """« Annuler le dernier tour » (garde-fous GF-14, GF-15) : la table efface la transcription du dernier tour avant
        de restaurer son propre état. Réservé à l'hôte (MJ de la campagne)."""
        game=load(session_id)
        if not svc.table.linked(session_id):
            raise Forbidden('A linked table is required')
        await delegated(game,p,body.subject_sub,need_gm=True)
        from rpg_gm_agents.table_guard import rewind
        return rewind(svc.engine,session_id,turn_id)

    @r.post('/sessions/{session_id}/turns/{turn_id}/cancel')
    async def cancel_turn(session_id:str,turn_id:str,body:CancelBody,p:P):
        game=load(session_id)
        if svc.table.linked(session_id):
            authority=await delegated(game,p,body.subject_sub)
            role,subject=authority.role,authority.subject_sub
        else:
            if not p.is_user: raise Forbidden('A linked table is required')
            if body.subject_sub is not None: raise Forbidden('Delegation requires the table identity')
            p.require_scope('gm-agents:turn')
            role=await require_member(p,game.campaign_ref,svc.membership)
            subject=p.sub
        result=await svc.turns.cancel(session_id,turn_id,body.operation_id,subject,role)
        if svc.table.linked(session_id):
            current=await delegated(game,p,body.subject_sub)
            if current.role!=role:
                raise Conflict('Cancellation authorizer changed')
        return result

    @r.post("/sessions/{session_id}/turns")
    async def post_turn(session_id: str, body: TurnBody, request: Request, p: P,
                        x_characters_token: Annotated[Optional[str], Header()] = None):
        p.require_scope("gm-agents:run" if svc.table.linked(session_id) else "gm-agents:turn")
        g = load(session_id)
        authority=None
        guard=None
        if svc.table.linked(session_id):
            authority=await delegated(g,p,body.subject_sub,actor_ref=body.actor.character_ref,mode=body.mode)
            role=authority.role
            sheet_cache={}  # propre à ce tour : voir TableBridge.authorize
            async def guard():
                return await delegated(g,p,body.subject_sub,actor_ref=body.actor.character_ref,mode=body.mode,
                    expected=authority.stamp,sheet_cache=sheet_cache)
        else:
            if body.subject_sub is not None:
                raise Forbidden('Delegation requires the table identity')
            if body.trigger is not None or body.x_card:
                raise Forbidden('Only the linked table sends a hidden-roll, correction, range request or X card turn')
            role = await require_member(p, g.campaign_ref, svc.membership)  # écriture : appartenance courante
        if body.mode == "human_gm" and role != "gm":
            raise Forbidden("GM role required")
        if body.trigger == "correction_forced" and role != "gm":
            raise Forbidden("Only the host overrides a refused correction")  # garde-fous GF-13
        cid = character_id(body.actor.character_ref)
        if role != "gm" and authority is None:
            from rpg_gm_agents.api.errors import request_id_var
            if not await owns(p, cid, x_characters_token, request_id_var.get()):
                raise NotFound("Not found")  # on ne confirme pas l'existence d'un PJ qui n'est pas le sien
        from rpg_gm_agents.api.errors import request_id_var
        req = TurnRequest(session_id=session_id, actor_ref=body.actor.character_ref, actor_name=authority.name if authority else body.actor.name,
                          text=body.text, lang=body.lang or g.lang, mode=body.mode, operation_id=str(body.operation_id),
                          request_id=request_id_var.get() or str(uuid.uuid4()),
                          subject_sub=authority.subject_sub if authority else p.sub,
                          command_hash=fingerprint(body.model_dump(mode='json', exclude={key for key, unset in
                              (('trigger', body.trigger is None), ('x_card', not body.x_card),
                               ('range_request_id', body.range_request_id is None), ('route_id', body.route_id is None)) if unset})),
                          authority_hash=authority.stamp if authority else '',authorize=guard,
                          roster_revision=bridge.roster_revision(g.id) if authority else None, trigger=body.trigger or '',
                          x_card=body.x_card, range_request_id=body.range_request_id or '', route_id=body.route_id or '')
        # La table liée range chaque événement à sa visibilité (événements MJ pour la seule console de l'hôte, refus de la
        # relecture compris, GF-24) : elle reçoit tout le tour, même celui d'un joueur. Un joueur qui appelle avec son
        # propre jeton garde la vue de son rôle.
        stream = await svc.turns.start(req, "gm" if authority and not p.is_user else role)

        async def with_keepalive():
            # Un commentaire SSE (ignoré par les lecteurs) part si aucun événement n'est arrivé depuis KEEPALIVE_SECONDS.
            events = stream.__aiter__()
            pending = asyncio.ensure_future(events.__anext__())
            try:
                while True:
                    done, _ = await asyncio.wait({pending}, timeout=KEEPALIVE_SECONDS)
                    if not done:
                        yield None
                        continue
                    try:
                        ev = pending.result()
                    except StopAsyncIteration:
                        return
                    yield ev
                    pending = asyncio.ensure_future(events.__anext__())
            finally:
                pending.cancel()

        async def frames():
            async with contextlib.aclosing(with_keepalive()) as events:
                async for ev in events:
                    if ev is None:
                        yield ": keepalive\n\n"
                        continue
                    if guard:
                        try:
                            await guard()
                        except GMError as e:
                            # Fin de flux explicite (YVE-167) : la table conclut l'action en échec avec ce code. L'événement
                            # retenu n'est pas transmis ; la trame d'erreur prend son numéro.
                            yield StoredEvent(ev.seq,'error','all',{'error':{'code':e.code,'message':e.message,
                                'details':e.details},'request_id':req.request_id},ev.turn_id).sse()
                            return
                    yield ev.sse()

        return StreamingResponse(frames(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @r.get("/sessions/{session_id}/turns/{turn_id}")
    async def get_turn(session_id: str, turn_id: str, p: P,subject_sub:str|None=None):
        p.require_scope("gm-agents:run" if svc.table.linked(session_id) else "gm-agents:turn")
        g = load(session_id)
        authority=await delegated(g,p,subject_sub) if svc.table.linked(session_id) else None
        if p.is_user and subject_sub is not None:
            raise Forbidden('Delegation requires the table identity')
        role = authority.role if authority else await require_member(p, g.campaign_ref, svc.membership, live=False)
        return turn_output(session_id,turn_id,role)

    @r.get("/sessions/{session_id}/turns", response_model=TurnPage)
    async def list_turns(session_id: str, p: P, limit: Annotated[int, Query(ge=1, le=200)] = 50,
                         offset: Annotated[int, Query(ge=0)] = 0,subject_sub:str|None=None):
        p.require_scope("gm-agents:run" if svc.table.linked(session_id) else "gm-agents:turn")
        g = load(session_id)
        if svc.table.linked(session_id):
            await delegated(g,p,subject_sub)
        else:
            if subject_sub is not None: raise Forbidden('Delegation requires the table identity')
            await require_member(p, g.campaign_ref, svc.membership, live=False)
        with Session(svc.engine) as s:
            total = s.exec(select(func.count()).select_from(Turn).where(Turn.session_id == session_id)).one()
            rows = s.exec(select(Turn).where(Turn.session_id == session_id).order_by(Turn.seq, Turn.id)
                          .offset(offset).limit(limit)).all()
            items = [TurnSummary(id=t.id, seq=t.seq, status=t.status, intent=t.intent, created_at=t.created_at)
                     for t in rows]
        return TurnPage(items=items, total=total, limit=limit, offset=offset)

    consult = ConsultService(svc)

    async def gm_session(body: ConsultBase, p: Principal) -> GameSession:
        p.require_scope("gm-agents:run" if svc.table.linked(body.session_id) else "gm-agents:consult")
        g = load(body.session_id)
        if not p.is_user:
            await delegated(g,p,body.subject_sub,need_gm=True)
        else:
            if body.subject_sub is not None:
                raise Forbidden('Delegation requires the table identity')
            await require_member(p, g.campaign_ref, svc.membership, need_gm=True)
        return g

    async def delegated_consult(kind,g,body,p,operation):
        if not svc.table.linked(g.id):
            return await operation(None)
        authority=await delegated(g,p,body.subject_sub,need_gm=True,
            actor_ref=body.actor_ref if kind=='arbiter' else None)
        values={'kind':kind,'body':body.model_dump(mode='json'),'authority':authority.stamp}
        prior=bridge.begin_consult(g.id,body.operation_id,values)
        if prior is not None:
            return prior
        sheet_cache={}  # propre à cette consultation : voir TableBridge.authorize
        async def guard():
            return await delegated(g,p,body.subject_sub,need_gm=True,
                actor_ref=body.actor_ref if kind=='arbiter' else None,expected=authority.stamp,sheet_cache=sheet_cache)
        try:
            result=await operation(guard)
            await guard()
        except BaseException:
            bridge.finish_consult(g.id,body.operation_id)
            raise
        bridge.finish_consult(g.id,body.operation_id,result)
        return result

    @r.post("/consult/arbiter")
    async def consult_arbiter(body: ConsultArbiter, p: P):
        g = await gm_session(body, p)
        async def operation(guard):
            return await consult.arbiter(g.id, body.subject_sub if not p.is_user else p.sub,
                body.actor_ref, body.text, body.lang, operation_id=body.operation_id,authorize=guard)
        return await delegated_consult('arbiter',g,body,p,operation)

    @r.post("/consult/narrator")
    async def consult_narrator(body: ConsultNarrator, p: P):
        g = await gm_session(body, p)
        async def operation(guard):
            return await consult.narrator(g.id,body.subject_sub if not p.is_user else p.sub,body.text,body.lang,body.scene_context,authorize=guard)
        return await delegated_consult('narrator',g,body,p,operation)

    @r.post("/consult/scene")
    async def consult_scene(body: ConsultBase, p: P):
        g = await gm_session(body, p)
        async def operation(guard):
            return await consult.scene(g.id,body.subject_sub if not p.is_user else p.sub,body.text,body.lang,authorize=guard)
        return await delegated_consult('scene',g,body,p,operation)

    architect = ArchitectService(svc)
    svc.architect = architect

    # IA intégrée au Studio avec la clé du membre (CDC « Créer un univers par chat », lot 7) : appelé par le codex au
    # nom du membre, avec son jeton utilisateur du codex (pas un jeton gm-agents) ; voir studio_assistant.
    studio = StudioAssistant(svc.registry)
    svc.studio_assistant = studio

    @r.post("/studio/assistant")
    async def studio_assistant(body: AssistantBody, request: Request):
        token, sub = await codex_user(svc.auth, request)
        return await studio.reply(token, sub, body, request_id_var.get() or str(uuid.uuid4()))

    async def gm_of(campaign_ref: str, p: Principal) -> None:
        p.require_scope("gm-agents:generate")
        await require_member(p, campaign_ref, svc.membership, need_gm=True)  # MJ de la campagne, appartenance courante

    @r.post("/generate/universe", status_code=202)
    async def generate_universe(body: GenerateBody, p: P):
        await gm_of(body.campaign_ref, p)
        job = architect.start(sub=p.sub, campaign_ref=body.campaign_ref, universe_ref=body.universe_ref,
                              edition_id=body.edition_id, lang=body.lang, size=body.size, instruction=body.instruction)
        return {"job_id": job.id, "status": job.status}

    @r.get("/generate/{job_id}")
    async def get_generation(job_id: str, p: P):
        p.require_scope("gm-agents:generate")
        job = architect.load(job_id, p.sub)
        await gm_of(job.campaign_ref, p)  # un MJ exclu de la campagne ne relit plus ses brouillons (secrets inclus)
        return architect.view(job)

    @r.put("/generate/{job_id}/draft")
    async def put_draft(job_id: str, draft: WorldDraft, p: P, size: Literal["small", "medium"] = "medium"):
        p.require_scope("gm-agents:generate")
        job = architect.load(job_id, p.sub)
        await gm_of(job.campaign_ref, p)
        return architect.view(await architect.replace_draft(job_id, p.sub, draft, size))

    @r.post("/generate/{job_id}/publish")
    async def publish_draft(job_id: str, body: PublishBody, p: P,
                            x_codex_token: Annotated[Optional[str], Header()] = None):
        p.require_scope("gm-agents:generate")
        job = architect.load(job_id, p.sub)
        await gm_of(job.campaign_ref, p)
        if not body.confirm_reviewed:
            raise ValidationFailed("The draft must be reviewed by a human before publication", reason="review_required")
        try:
            if not x_codex_token or unverified_claims(x_codex_token).get("sub") != p.sub:
                raise Forbidden("A codex token of the same user is required", reason="codex_token_required")
        except GMError as e:
            raise Forbidden("A codex token of the same user is required", reason="codex_token_required") from None
        return await architect.publish(job_id, p.sub, x_codex_token, body.draft_hash)

    def media_out(m) -> MediaOut:
        return MediaOut(job_id=m.job_id, turn_id=m.turn_id, kind=m.kind, status=m.status, asset_ids=list(m.asset_ids or []),
                        error_code=m.error_code, created_at=m.created_at)

    @r.get("/sessions/{session_id}/media", response_model=MediaPage)
    async def list_media(session_id: str, p: P, limit: Annotated[int, Query(ge=1, le=200)] = 50,
                         offset: Annotated[int, Query(ge=0)] = 0):
        p.require_scope("gm-agents:run" if svc.table.linked(session_id) else "gm-agents:turn")
        g = load(session_id)
        await require_member(p, g.campaign_ref, svc.membership, live=False)
        with Session(svc.engine) as s:
            total = s.exec(select(func.count()).select_from(MediaRequest).where(
                MediaRequest.session_id == session_id, MediaRequest.job_id != "")).one()
            rows = s.exec(select(MediaRequest).where(MediaRequest.session_id == session_id, MediaRequest.job_id != "")
                          .order_by(MediaRequest.id).offset(offset).limit(limit)).all()
            items = [media_out(m) for m in rows]
        return MediaPage(items=items, total=total, limit=limit, offset=offset)

    @r.get("/sessions/{session_id}/media/{job_id:path}", response_model=MediaOut)
    async def get_media(session_id: str, job_id: str, p: P):
        """Statut d'un média demandé pour la session (relai de `get_job`). Le fichier se récupère chez rpg-media."""
        p.require_scope("gm-agents:run" if svc.table.linked(session_id) else "gm-agents:turn")
        g = load(session_id)
        await require_member(p, g.campaign_ref, svc.membership, live=False)
        with Session(svc.engine) as s:
            m = s.exec(select(MediaRequest).where(MediaRequest.session_id == session_id,
                                                  MediaRequest.job_id.in_((job_id, "job/" + job_id)))).first()
            if m is None or not m.job_id:
                raise NotFound("Not found")
            s.expunge(m)
        if m.status not in ("done", "failed"):  # état final : plus d'appel amont
            ctx = CallContext(view="gm", session_id=session_id, campaign_ref=g.campaign_ref, universe_ref=g.universe_ref,
                              edition_id=g.edition_id, lang=g.lang)
            now = time.monotonic()
            if now - refreshed.get(m.job_id, 0.0) < 2.0:  # pas d'appel amont à chaque requête
                return media_out(m)
            refreshed[m.job_id] = now
            if len(refreshed) > 5000:
                refreshed.clear()
            res = await svc.registry.call(ENGINE, "get_job", {"ident": m.job_id.removeprefix("job/")}, ctx)  # media : UUID nu
            if not res.ok:
                log_event("media.refresh_failed", code=res.error_code or "error", session_id=session_id)
            if res.ok and res.data.get("status") in ("queued", "running", "done", "failed"):
                m = settle_job(svc.engine, m.id, res.data) or m  # un échec observé ici est aussi journalisé (une seule fois)
        return media_out(m)

    return r
