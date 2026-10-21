"""Narrow service/table delegation; authority always comes from the live hub."""
import hashlib
import asyncio
import json
import re
import time
from dataclasses import dataclass
from uuid import UUID
from urllib.parse import urlsplit

import httpx
from sqlalchemy import Column, JSON
from sqlmodel import Field, Session, SQLModel, select

from rpg_gm_agents.auth import require_member
from rpg_gm_agents.errors import Conflict, Forbidden, NotFound, Unauthorized, UpstreamUnavailable, ValidationFailed
from rpg_gm_agents.mcp_clients.registry import ENGINE, CallContext
from rpg_gm_agents.mcp_clients.tokens import outgoing_request_id
from rpg_gm_agents.refs import normalize_universe_ref
from rpg_gm_agents.table_dice import TableLink


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


class BridgeSessionReceipt(SQLModel, table=True):
    operation_id: str = Field(primary_key=True)
    subject_sub: str
    fingerprint: str
    session_id: str = Field(foreign_key='game_session.id')


class BridgeTurn(SQLModel, table=True):
    turn_id: str = Field(primary_key=True, foreign_key='turn.id')
    subject_sub: str
    command_hash: str
    authority_hash: str
    cancel_requested: bool = False


class BridgeCancelReceipt(SQLModel, table=True):
    operation_id: str = Field(primary_key=True)
    subject_sub: str
    turn_id: str
    result: dict = Field(sa_column=Column(JSON, nullable=False))


class BridgeConsultReceipt(SQLModel, table=True):
    session_id: str = Field(primary_key=True, foreign_key='game_session.id')
    operation_id: str = Field(primary_key=True)
    fingerprint: str
    status: str = 'pending'
    result: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))


class RosterState(SQLModel, table=True):
    session_id: str = Field(primary_key=True,foreign_key='game_session.id')
    revision: int = 1


class RosterSyncReceipt(SQLModel, table=True):
    session_id: str = Field(primary_key=True,foreign_key='game_session.id')
    operation_id: str = Field(primary_key=True)
    subject_sub: str
    fingerprint: str
    result: dict = Field(sa_column=Column(JSON,nullable=False))


@dataclass
class Authority:
    subject_sub: str
    role: str
    context: dict
    owners: dict
    stamp: str
    name: str = ''


AUTHORITY_SHEET_FIELDS=('id','owner_sub','campaign_ref','edition_id','universe_ref','name')


class TableBridge:
    def __init__(self, services):
        self.s = services
        for model in (BridgeSessionReceipt, BridgeTurn, BridgeCancelReceipt, BridgeConsultReceipt,RosterState,RosterSyncReceipt):
            model.__table__.create(self.s.engine, checkfirst=True)
        # Additive migration: old linked sessions start at roster revision 1.
        with Session(self.s.engine) as db:
            for session_id in db.exec(select(TableLink.session_id)):
                if db.get(RosterState,session_id) is None:
                    db.add(RosterState(session_id=session_id))
            db.commit()

    def machine(self, principal):
        if not principal.is_user:
            if principal.sub != 'service/table':
                raise Forbidden('Only the table delegation is supported')
            principal.require_scope('gm-agents:run')
        return not principal.is_user

    def credentials(self,principal):
        machine=self.machine(principal)
        principal.require_scope('gm-agents:run')
        if type(principal.claims.get('exp')) is not int or principal.claims['exp']<=time.time():
            raise Unauthorized('Authentication expired')
        return machine

    def projection(self,data,subject,role,table_id,need_gm):
        if role not in ('gm','player'): raise NotFound('Not found')
        if need_gm and role!='gm': raise Forbidden('GM role required')
        if data['session'].get('state')!='running': raise Conflict('Table session is not running',reason='session_closed')
        if data.get('gm_type') not in ('ai','human'): raise UpstreamUnavailable(reason='invalid_hub_context')
        owners={}
        for row in data['participants']:
            ref=row.get('character_ref')
            if row.get('role') in ('player','gm') and ref:
                if (not isinstance(ref,str) or not re.fullmatch(r'characters:character/[0-9a-f-]{36}',ref)
                        or not isinstance(row.get('user_id'),str) or ref in owners):
                    raise UpstreamUnavailable(reason='invalid_hub_context')
                owners[ref]=row['user_id']
        if role=='player' and subject not in owners.values(): raise NotFound('Not found')
        stamp=fingerprint({'table_session_id':table_id,'campaign_ref':data['campaign_ref'],
            'universe_ref':normalize_universe_ref(data['universe_ref']),'edition_id':data['edition_id'],
            'gm_type':data['gm_type'],'owners':owners,'subject_sub':subject,'role':role})
        return owners,stamp

    async def context(self, table_id):
        try:
            if str(UUID(table_id)) != table_id:
                raise ValueError()
            membership = self.s.membership
            origin, tokens = membership._url, membership._tokens
            parsed=urlsplit(origin)
            if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
                    or parsed.path not in ('','/') or parsed.scheme!='https' and not
                    (self.s.settings.env=='dev' and parsed.scheme=='http' and parsed.hostname in ('localhost','127.0.0.1','::1'))):
                raise ValueError()
            token = await tokens.token('rpg-hub', ['hub:read'])
            rows, offset, root = [], 0, None
            async with httpx.AsyncClient(timeout=5, trust_env=False, follow_redirects=False,
                    transport=getattr(membership, '_transport', None)) as client:
                while True:
                    async with client.stream('GET', origin + '/api/v1/sessions/' + table_id + '/context',
                            headers={'Authorization':'Bearer '+token,'X-Request-ID':outgoing_request_id()}, params={'limit':200,'offset':offset}) as response:
                        if response.status_code == 404:
                            raise NotFound('Not found')
                        if response.status_code != 200:
                            raise UpstreamUnavailable(reason='hub_unavailable')
                        raw=bytearray()
                        async for chunk in response.aiter_bytes():
                            raw.extend(chunk)
                            if len(raw)>262144:
                                raise ValueError()
                    data=json.loads(raw)
                    if (not isinstance(data,dict) or data.get('session',{}).get('id')!='session/'+table_id
                            or not isinstance(data.get('participants'),list) or type(data.get('total')) is not int
                            or not 0<=data['total']<=10000):
                        raise ValueError()
                    if root is None:
                        root=data
                    elif any(data.get(key)!=root.get(key) for key in ('campaign_ref','universe_ref','edition_id','gm_type','total','session')):
                        raise Conflict('Hub context changed')
                    rows.extend(data['participants'])
                    offset+=len(data['participants'])
                    if offset>=data['total']:
                        root['participants']=rows
                        return root
                    if not data['participants']:
                        raise ValueError()
        except (NotFound,Conflict,UpstreamUnavailable):
            raise
        except Exception:
            raise UpstreamUnavailable(reason='hub_unavailable') from None

    async def authorize(self, principal, table_id, subject_sub=None, *, need_gm=False,
                        actor_ref=None, mode=None, expected=None, sheet_cache=None):
        """`sheet_cache` (dict propre à UN tour/UNE consultation) dédoublonne la relecture de la fiche du PJ par les gardes
        d'autorité répétées : seuls les champs d'autorité (propriétaire, campagne, édition, univers, nom) sont gardés, jamais
        l'état (PV, emplacements), et au plus `auth_sheet_ttl_s` secondes. Le hub (contexte, appartenance, rôle) est relu à
        chaque garde, sans cache."""
        machine=self.credentials(principal)
        subject=subject_sub if machine else principal.sub
        if not machine and subject_sub is not None:
            raise Forbidden('Delegation requires the table identity')
        if not isinstance(subject,str) or not re.fullmatch(r'user/[0-9a-f-]{36}',subject):
            raise ValidationFailed('A human subject_sub is required')
        try:
            if str(UUID(subject[5:]))!=subject[5:]: raise ValueError()
        except ValueError:
            raise ValidationFailed('A canonical human subject_sub is required') from None
        data=await self.context(table_id)
        self.credentials(principal)
        campaign=data['campaign_ref']
        if machine:
            await require_member(principal,campaign,self.s.membership,need_gm=True)
        else:
            principal.require_scope('gm-agents:run')
            await require_member(principal,campaign,self.s.membership)
        self.credentials(principal)
        role=await self.s.membership.role(subject,campaign)
        self.credentials(principal)
        owners,stamp=self.projection(data,subject,role,table_id,need_gm)
        name=''
        if actor_ref:
            if actor_ref not in owners or role=='player' and owners[actor_ref]!=subject:
                raise NotFound('Not found')
            ctx=CallContext(view='gm',campaign_ref=campaign,universe_ref=data['universe_ref'],
                edition_id=data['edition_id'],character_ids=frozenset([actor_ref.split('/')[-1]]))
            ttl=self.s.settings.auth_sheet_ttl_s if sheet_cache is not None else 0.0  # settings lus seulement si un cache est fourni
            hit=sheet_cache.get(actor_ref) if sheet_cache is not None and ttl>0 else None
            if hit is not None and time.monotonic()-hit[0]<=ttl:
                sheet=hit[1]
            else:
                result=await self.s.registry.call(ENGINE,'get_character_authority',{'ident':actor_ref.split('/')[-1]},ctx)
                self.credentials(principal)
                sheet=result.data if result.ok else {}
                if sheet_cache is not None and ttl>0 and result.ok:
                    sheet_cache[actor_ref]=(time.monotonic(),{k:sheet[k] for k in AUTHORITY_SHEET_FIELDS if k in sheet})
            self.credentials(principal)
            if (sheet.get('id')!=actor_ref.removeprefix('characters:') or sheet.get('owner_sub')!=owners[actor_ref]
                    or sheet.get('campaign_ref')!=campaign or sheet.get('edition_id')!=data['edition_id']
                    or normalize_universe_ref(sheet.get('universe_ref',''))!=normalize_universe_ref(data['universe_ref'])):
                raise NotFound('Not found')
            name=str(sheet.get('name') or 'Character')[:60]
        if mode:
            if data['gm_type']=='human' and (mode!='human_gm' or role!='gm'):
                raise Forbidden('Human GM mode requires a GM consultation')
            if data['gm_type']=='ai' and mode!='ai_gm':
                raise Conflict('The requested mode differs from the hub mode')
        if expected is not None and expected!=stamp:
            raise Conflict('Authoritative context changed',reason='context_changed')
        # MCP lookups may outlive a roster assignment or the JWT. Refresh the actual
        # hub context, then both identities, before granting any authority.
        fresh=await self.context(table_id)
        self.credentials(principal)
        if fresh.get('campaign_ref')!=campaign: raise Conflict('Table binding changed')
        await require_member(principal,campaign,self.s.membership,need_gm=machine)
        self.credentials(principal)
        fresh_role=await self.s.membership.role(subject,campaign)
        self.credentials(principal)
        fresh_owners,fresh_stamp=self.projection(fresh,subject,fresh_role,table_id,need_gm)
        if fresh_stamp!=stamp:
            raise Conflict('Authoritative context changed',reason='context_changed')
        self.credentials(principal)
        return Authority(subject,fresh_role,fresh,fresh_owners,fresh_stamp,name)

    def link(self, session_id):
        link=self.s.table.linked(session_id)
        if link is None:
            raise NotFound('Not found')
        return link

    def verify_binding(self, game, authority):
        if (game.campaign_ref!=authority.context['campaign_ref']
                or normalize_universe_ref(game.universe_ref)!=normalize_universe_ref(authority.context['universe_ref'])
                or game.edition_id!=authority.context['edition_id']):
            raise Conflict('Table binding changed')

    def roster_revision(self,session_id):
        with Session(self.s.engine) as db:
            state=db.get(RosterState,session_id)
            return state.revision if state else None

    async def sync_roster(self,game,principal,subject_sub,operation_id,expected_revision):
        from rpg_gm_agents.db import GameSession,Turn
        link=self.link(game.id)
        authority=await self.authorize(principal,link.table_session_id,subject_sub,need_gm=True)
        self.verify_binding(game,authority)
        hashed=fingerprint({'operation_id':str(operation_id),'expected_roster_revision':expected_revision,
            'subject_sub':authority.subject_sub})

        def prior(db):
            receipt=db.get(RosterSyncReceipt,(game.id,str(operation_id)))
            if receipt:
                if receipt.subject_sub!=authority.subject_sub or receipt.fingerprint!=hashed:
                    raise Conflict('Roster operation changed')
                return receipt.result
            return None

        with Session(self.s.engine) as db:
            result=prior(db)
            if result is not None: return result
        lock=self.s.turns._locks.setdefault(game.id,asyncio.Lock())
        if lock.locked(): raise Conflict('Turn or roster synchronization in progress',reason='turn_in_progress')
        await lock.acquire()
        try:
            with Session(self.s.engine) as db:
                if db.exec(select(Turn).where(Turn.session_id==game.id,Turn.status=='running')).first():
                    raise Conflict('Turn in progress',reason='turn_in_progress')
                revision=db.get(RosterState,game.id)
                if revision is None or revision.revision!=expected_revision:
                    raise Conflict('Roster revision changed',reason='roster_changed')
            if not 1<=len(authority.owners)<=12:
                raise ValidationFailed('The active table roster must contain 1 to 12 characters')
            names={}
            for ref in sorted(authority.owners):
                current=await self.authorize(principal,link.table_session_id,subject_sub,need_gm=True,
                    actor_ref=ref,expected=authority.stamp)
                names[ref.split('/')[-1]]=current.name
            current=await self.authorize(principal,link.table_session_id,subject_sub,need_gm=True,expected=authority.stamp)
            self.verify_binding(game,current)
            with Session(self.s.engine) as db:
                if self.s.engine.dialect.name=='sqlite': db.connection().exec_driver_sql('BEGIN IMMEDIATE')
                row=db.exec(select(GameSession).where(GameSession.id==game.id).with_for_update()).one()
                self.credentials(principal)
                result=prior(db)
                if result is not None: return result
                if db.exec(select(Turn).where(Turn.session_id==game.id,Turn.status=='running')).first():
                    raise Conflict('Turn in progress',reason='turn_in_progress')
                revision=db.get(RosterState,game.id)
                if revision is None or revision.revision!=expected_revision:
                    raise Conflict('Roster revision changed',reason='roster_changed')
                if row.status!='open': raise Conflict('Session is closed',reason='session_closed')
                row.character_ids=list(names)
                row.character_names=names
                revision.revision+=1
                result={'session_id':row.id,'table_session_id':link.table_session_id,'operation_id':str(operation_id),
                    'roster_revision':revision.revision,'character_refs':['characters:character/'+ident for ident in names]}
                db.add(row);db.add(revision)
                db.add(RosterSyncReceipt(session_id=row.id,operation_id=str(operation_id),subject_sub=authority.subject_sub,
                    fingerprint=hashed,result=result))
                db.commit()
                return result
        finally:
            lock.release()
            if self.s.turns._locks.get(game.id) is lock: self.s.turns._locks.pop(game.id,None)

    def begin_consult(self, session_id, operation_id, values):
        if operation_id is None:
            raise ValidationFailed('operation_id is required')
        hashed=fingerprint(values)
        with Session(self.s.engine) as db:
            if self.s.engine.dialect.name=='sqlite':
                db.connection().exec_driver_sql('BEGIN IMMEDIATE')
            receipt=db.get(BridgeConsultReceipt,(session_id,str(operation_id)))
            if receipt:
                if receipt.fingerprint!=hashed or receipt.status!='done':
                    raise Conflict('Consultation pending, failed or changed')
                return receipt.result
            db.add(BridgeConsultReceipt(session_id=session_id,operation_id=str(operation_id),fingerprint=hashed))
            db.commit()
        return None

    def finish_consult(self, session_id, operation_id, result=None):
        with Session(self.s.engine) as db:
            receipt=db.get(BridgeConsultReceipt,(session_id,str(operation_id)))
            receipt.status='done' if result is not None else 'failed'
            receipt.result=result or {}
            db.add(receipt);db.commit()
