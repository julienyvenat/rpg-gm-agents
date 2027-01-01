"""Assemblage des dépendances du service (production : variables d'environnement ; tests : injection)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping

from sqlmodel import Session

from rpg_gm_agents.agents.arbiter import Arbiter, register_dice_tool
from rpg_gm_agents.agents.director import MediaDirector
from rpg_gm_agents.table_combat import TableCombat
from rpg_gm_agents.agents.narrator import Narrator
from rpg_gm_agents.auth import Authenticator, HubMembership, StaticMembership, make_jwks_cache
from rpg_gm_agents.config import Settings
from rpg_gm_agents.db import ToolTraceRow, make_engine
from rpg_gm_agents.errors import ConfigError
from rpg_gm_agents.llm.budget import SessionBudgets
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.factory import make_client
from rpg_gm_agents.mcp_clients.backend import HttpMcpBackend, ToolBackend
from rpg_gm_agents.mcp_clients.registry import ToolRegistry, ToolTrace
from rpg_gm_agents.mcp_clients.tokens import FileTokenProvider, HubTokenProvider, StaticTokenProvider, TokenProvider
from rpg_gm_agents.memory import SessionMemory
from rpg_gm_agents.turns import TurnService
from rpg_gm_agents.table_dice import TableDice, register_mode_tool, register_private_tools, register_rules_tools

SERVICES = ("rules", "characters", "codex", "media", "hub")


@dataclass
class Services:
    settings: Settings
    engine: Any
    llm: LLMClient
    registry: ToolRegistry
    memory: SessionMemory
    arbiter: Arbiter
    narrator: Narrator
    turns: TurnService
    auth: Authenticator
    membership: Any
    tokens: TokenProvider
    budgets: SessionBudgets
    table: Any = None
    architect: Any = None  # ArchitectService (posé par build_router)
    studio_assistant: Any = None  # StudioAssistant : IA intégrée au Studio, clé du membre (posé par build_router)
    campaign_memory: Any = None  # CampaignMemoryService : IA de mémoire de campagne (CDC mémoire, lot 1)
    campaign_journal: Any = None  # CampaignJournal : textes du journal de campagne en PDF (CDC Exports PDF, lot 2)


def _token_provider(env: Mapping[str, str], settings: Settings) -> TokenProvider:
    if env.get("GM_AGENTS_HUB_URL") and env.get("GM_AGENTS_HUB_SECRET"):
        return HubTokenProvider(env["GM_AGENTS_HUB_URL"], "gm-agents", env["GM_AGENTS_HUB_SECRET"], env=settings.env)
    if env.get("GM_AGENTS_TOKEN_DIR"):
        return FileTokenProvider(env["GM_AGENTS_TOKEN_DIR"], env=settings.env)
    return StaticTokenProvider({}, env=settings.env)  # aucun jeton : les appels sortants échouent proprement


def build_services(*, env: Mapping[str, str] | None = None, settings: Settings | None = None,
                   llm: LLMClient | None = None, backends: Mapping[str, ToolBackend] | None = None,
                   tokens: TokenProvider | None = None, membership: Any = None, auth: Authenticator | None = None,
                   engine: Any = None, enable_planned: bool | None = None, offline_dice: bool = False) -> Services:
    e = os.environ if env is None else env
    settings = settings or Settings.from_env(e)
    production = settings.env == "production"
    development = settings.env == "dev"
    tokens = tokens or _token_provider(e, settings)
    if backends is None:
        backends = {s: HttpMcpBackend(e[f"{s.upper()}_MCP_URL"]) for s in SERVICES if e.get(f"{s.upper()}_MCP_URL")}
    if membership is None:
        if e.get("GM_AGENTS_HUB_URL"):
            membership = HubMembership(e["GM_AGENTS_HUB_URL"], tokens, development=development)
        elif production:
            raise ConfigError("GM_AGENTS_HUB_URL is required in production", reason="hub_required")
        else:
            membership = StaticMembership()  # dev : aucune appartenance → les actions d'écriture sont refusées
    if auth is None:
        issuer = e.get("GM_AGENTS_ISSUER") or e.get("GM_AGENTS_HUB_URL")
        url, file = e.get("GM_AGENTS_JWKS_URL"), e.get("GM_AGENTS_JWKS_FILE")
        if not url and not file and e.get("GM_AGENTS_HUB_URL"):
            url = e["GM_AGENTS_HUB_URL"].rstrip("/") + "/.well-known/jwks.json"
        # rpg-kit : fichier JWKS et HTTP loopback refusés hors dev (ConfigError au démarrage) ; l'issuer de dev
        # `urn:rpg:dev:` n'est accepté qu'en dev, et toujours comparé à l'identique à l'issuer configuré.
        jwks = make_jwks_cache(url=url, file=file, development=development) if url or file else None
        auth = Authenticator(jwks, issuer=issuer)
    engine = engine or make_engine()
    from rpg_gm_agents.demo import DemoCampaign
    DemoCampaign.__table__.create(engine, checkfirst=True)  # parties de démo du hub (CDC Parcours, lot 4)
    llm = llm or make_client(settings)
    if llm.on_call is None and llm.provider.name != "fake":
        from rpg_gm_agents.costs import CostLedger
        llm.on_call = CostLedger(engine, settings.cost_run)  # suivi des coûts par test et par agent (CDC Claude API)
    if llm.guard is None and llm.provider.name == "anthropic":
        from rpg_gm_agents.llm.guard import ClaudeGuard, notifier_from_env
        # Plafonds du crédit Claude API, bascule sur le faux fournisseur réactif et alertes (CDC Claude API, lot 3)
        llm.guard = ClaudeGuard(engine, run_budget=settings.run_cap(), daily_budget=settings.daily_budget,
                                monthly_budget=settings.monthly_budget, notify=notifier_from_env(e),
                                currency=settings.cost_currency)

    if llm.router is None and e.get("GM_AGENTS_HUB_URL"):
        from rpg_gm_agents.llm.members import HubProviders, MemberRouter, load_master_key
        # Fournisseur de la partie choisi par l'hôte au hub (CDC Fournisseurs d'IA en production, lots 2 et 3). En
        # production hors préprod, aucune partie n'utilise le fournisseur du serveur (FIP-3).
        llm.router = MemberRouter(engine, HubProviders(e["GM_AGENTS_HUB_URL"], tokens),
                                  load_master_key(e.get("GM_AGENTS_PROVIDER_KEY_FILE")), settings,
                                  members_only=production and e.get("GM_AGENTS_DEPLOYMENT", "").strip().lower() != "preprod")

    def sink(tr: ToolTrace) -> None:
        with Session(engine) as s:
            s.add(ToolTraceRow(session_id=tr.session_id, turn_id=tr.turn_id, role=tr.role, tool=tr.tool,
                               upstream=tr.service, args_hash=tr.args_hash, ok=tr.ok, error_code=tr.error_code,
                               duration_ms=tr.duration_ms))
            s.commit()

    registry = ToolRegistry(backends, tokens, trace_sink=sink,
                            enable_planned=bool(e.get("GM_AGENTS_ENABLE_PLANNED_TOOLS")) if enable_planned is None else enable_planned,
                            codex_player_projection=e.get("GM_AGENTS_CODEX_PLAYER_VIEW", "") == "projection")
    register_dice_tool(registry)
    memory = SessionMemory(engine)
    arbiter, narrator = Arbiter(llm, registry), Narrator(llm, registry, memory)
    budgets = SessionBudgets()  # un SessionBudget partagé par session : plafonds garantis en concurrence
    media = MediaDirector(llm, registry, engine, settings, budgets)
    table = TableDice(engine, settings, tokens, e.get('TABLE_MCP_URL'), backends.get('table'), offline=offline_dice)
    if llm.router is not None and getattr(llm.router, "notify", False) is None:
        # Relève (lot 4, FIP-18, FIP-19) : la table annonce la relève à tous et, sans relève, donne la main à l'hôte.
        llm.router.notify = table.report_relief
    register_mode_tool(registry, table)
    register_private_tools(registry, table)
    register_rules_tools(registry, table)
    from rpg_gm_agents.hidden_rolls import register_hidden_roll_tools
    hidden = register_hidden_roll_tools(registry, table)
    from rpg_gm_agents.table_scenes import TableScenes, register_scene_tools
    scenes = TableScenes(table)  # contenu préparé du scénario, lu et déclenché à la table (préparation, lot 5)
    register_scene_tools(registry, scenes)
    from rpg_gm_agents.table_loot import register_loot_tools
    register_loot_tools(registry, scenes)  # butin, lot 2 : distribuer le butin préparé ou improvisé (BU-8, BU-9)
    from rpg_gm_agents.safety import TableSafety
    safety = TableSafety(registry, llm)  # limites de la table : narrateur (garde-fous GF-4) et tables aléatoires (TA-9)
    from rpg_gm_agents.random_tables import register_random_table_tools
    register_random_table_tools(registry, table, memory, safety)  # tables aléatoires, lots 2 et 4 : tirer hors scénario
    from rpg_gm_agents.npc_voice import NpcVoice, register_npc_tools
    register_npc_tools(registry, NpcVoice(registry, scenes, table, settings))  # PNJ en session (identité des PNJ, lot 5)
    turns = TurnService(engine=engine, settings=settings, llm=llm, registry=registry, memory=memory,
                        arbiter=arbiter, narrator=narrator, media=media, budgets=budgets, dice_factory=table.roller,
                        combat=TableCombat(table), hidden=hidden)
    turns.scenes = scenes
    turns.table = table  # « Demander au MJ » : la décision du MJ IA va à la table (mesure des distances, MD-14)
    turns.safety = safety
    from rpg_gm_agents.campaign_memory import CampaignMemoryService
    campaign_memory = CampaignMemoryService(engine=engine, settings=settings, llm=llm, registry=registry, memory=memory,
                                            membership=membership)
    from rpg_gm_agents.turn_review import TurnReviewer
    # Relecture de chaque tour du MJ IA avant envoi (garde-fous GF-16 à GF-20).
    turns.reviewer = TurnReviewer(engine=engine, registry=registry, llm=llm, safety=turns.safety, scenes=scenes,
                                  combat=turns.combat, campaign_memory=campaign_memory)
    turns.campaign_memory = campaign_memory  # relevé par lots après les tours, jamais attendu par le tour
    narrator.recaps = lambda campaign_ref, session_id: getattr(
        campaign_memory.recap_for(campaign_ref, before=session_id), "text", None)  # « Précédemment… » (lot 2)
    narrator.world_news = campaign_memory.world.rumors  # nouvelles du monde partagé (partage d'univers, lot 3)
    services = Services(settings, engine, llm, registry, memory, arbiter, narrator, turns, auth, membership, tokens, budgets,
                        table, campaign_memory=campaign_memory)
    from rpg_gm_agents.campaign_journal import CampaignJournal
    services.campaign_journal = CampaignJournal(engine=engine, settings=settings, llm=llm)
    from rpg_gm_agents.preparation_service import PreparationService
    from rpg_gm_agents.anticipation import Anticipation
    turns.anticipation = Anticipation(services, scenes)  # ce qui arrive bientôt en partie (accès rapide, lot 5)
    campaign_memory.prepare = lambda owners, lang: PreparationService(services).run(
        lang=lang, owners=owners, limit=len(owners))  # scènes probables de la séance suivante (mémoire, lot 5)
    return services


def recover_interrupted(services: Services) -> None:
    """Après un arrêt brutal du service principal : ses tours restés `running` deviennent `failed`, ses générations
    d'architecte interrompues sont reprises. Seul `serve`, qui joue les tours et les générations, l'appelle : les autres
    processus sur la même base (`prepare --watch`, `identities --watch`, `translate-rules`, MCP stdio) ne touchent jamais
    au travail en cours du service principal (YVE-541)."""
    services.turns.recover_interrupted()
    _recover_jobs(services.engine)


def _recover_jobs(engine) -> None:
    """Générations/publications d'architecte interrompues par un arrêt brutal (voir ArchitectService.recover_interrupted)."""
    from sqlmodel import select as _select
    from rpg_gm_agents.db import GenerationJob

    with Session(engine) as s:
        for job in s.exec(_select(GenerationJob).where(GenerationJob.status.in_(("running", "publishing")))).all():
            if job.status == "running":
                job.status, job.error_code = "failed", "interrupted"
            else:
                job.status = "ready"
            s.add(job)
        s.commit()
