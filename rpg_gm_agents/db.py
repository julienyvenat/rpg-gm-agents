"""Stockage SQLModel (SQLite en dev, Postgres en prod) : sessions, tours, événements, mémoire, traces."""
from __future__ import annotations

import os
import secrets
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import JSON, Column, UniqueConstraint, event, update
from sqlmodel import Field, SQLModel, create_engine

from rpg_gm_agents.logging_utils import log_event
from rpg_gm_agents.config import Limits


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return str(uuid.uuid4())


class GameSession(SQLModel, table=True):
    __tablename__ = "game_session"
    id: str = Field(default_factory=new_id, primary_key=True)
    campaign_ref: str
    universe_ref: str
    edition_id: str
    owner_sub: str
    seed: str = Field(default_factory=lambda: secrets.token_hex(16), repr=False, exclude=True)  # secrète : jamais sérialisée
    status: str = "open"  # open | closed
    character_ids: list[str] = Field(default_factory=list, sa_column=Column(JSON))  # PJ de la session (UUID)
    character_names: dict[str, str] = Field(default_factory=dict, sa_column=Column(JSON))
    lang: str = "en"
    budget_tokens: int = Limits().max_tokens_per_session  # = Limits.max_tokens_per_session (docs/budget.md) ; la session le fixe à la création
    budget_eur: float = Limits().max_eur_per_session
    spent_tokens: int = 0
    spent_eur: float = 0.0
    consult_seq: int = 0  # compteur atomique des consultations (espace de jets et identifiants)
    created_at: datetime = Field(default_factory=utcnow)
    closed_at: Optional[datetime] = None


class Turn(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("session_id", "seq"), UniqueConstraint("session_id", "operation_id"))
    id: str = Field(default_factory=new_id, primary_key=True)
    session_id: str = Field(foreign_key="game_session.id", index=True)
    seq: int
    operation_id: str
    actor_ref: str
    input_hash: str  # jamais le texte brut dans les logs ; le texte vit dans MemoryMessage
    intent: Optional[str] = None
    status: str = "running"  # running | completed | failed
    usage: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow)


class TurnReview(SQLModel, table=True):
    """Relecture d'un tour du MJ IA (garde-fous GF-16 à GF-20) : identifiants et thèmes rendus, étage, verdict, durée.

    Jamais de nom de joueur ni de limite : des ids du codex, des ids de thèmes et des codes de refus. `correction` :
    raisons d'un refus tardif de l'étage 2, à corriger au tour suivant (`corrected_by`)."""
    __tablename__ = "turn_review"
    turn_id: str = Field(foreign_key="turn.id", primary_key=True)
    session_id: str = Field(foreign_key="game_session.id", index=True)
    cites: Optional[dict[str, Any]] = Field(default=None, sa_column=Column(JSON))
    stage: int = 1  # 0 : rien à relire ; 1 : code ; 2 : petit modèle
    verdict: str = "pass"  # pass | rewritten | stripped | late | unavailable
    duration_ms: int = 0
    reasons: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    attempts: int = 1
    late_verdict: Optional[str] = None  # verdict de l'étage 2 arrivé après le départ du tour
    correction: Optional[list[str]] = Field(default=None, sa_column=Column(JSON))
    corrected_by: Optional[str] = None
    created_at: datetime = Field(default_factory=utcnow)


class SessionSuspension(SQLModel, table=True):
    """MJ IA suspendu par l'hôte depuis la console de la table (H-5) : aucun nouveau tour tant qu'il n'est pas repris."""
    __tablename__ = "session_suspension"
    session_id: str = Field(foreign_key="game_session.id", primary_key=True)
    suspended: bool = False
    updated_by: str
    operation_id: str
    updated_at: datetime = Field(default_factory=utcnow)


class SuspensionReceipt(SQLModel, table=True):
    """Une opération suspend/resume n'est appliquée qu'une fois : rejouée plus tard, elle ne change plus rien."""
    __tablename__ = "session_suspension_receipt"
    session_id: str = Field(foreign_key="game_session.id", primary_key=True)
    operation_id: str = Field(primary_key=True)
    suspended: bool


def suspended(db, session_id) -> bool:
    row = db.get(SessionSuspension, session_id)
    return bool(row and row.suspended)


class CampaignModelChoice(SQLModel, table=True):
    __tablename__ = 'campaign_model_choice'
    campaign_ref: str = Field(primary_key=True)
    model_id: Optional[str] = None
    version: int = 0


class TurnModelSnapshot(SQLModel, table=True):
    __tablename__ = 'turn_model_snapshot'
    turn_id: str = Field(primary_key=True, foreign_key='turn.id')
    models: dict[str, str] = Field(sa_column=Column(JSON, nullable=False))
    choice_version: int = 0


class TurnEvent(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("turn_id", "seq"),)
    id: Optional[int] = Field(default=None, primary_key=True)
    turn_id: str = Field(foreign_key="turn.id", index=True)
    seq: int
    event: str
    visibility: str = "all"  # all | gm
    data: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))


class MemoryMessage(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("session_id", "seq"),)
    id: Optional[int] = Field(default=None, primary_key=True)
    session_id: str = Field(foreign_key="game_session.id", index=True)
    seq: int
    role: str  # player | gm | system
    visibility: str = "gm"  # all | gm : par défaut la plus restrictive
    text: str
    turn_id: Optional[str] = None
    created_at: datetime = Field(default_factory=utcnow)


class MemorySummary(SQLModel, table=True):
    """Résumé glissant par portée : `all` ne résume que les messages publics, `gm` résume tout."""

    __table_args__ = (UniqueConstraint("session_id", "scope"),)
    id: Optional[int] = Field(default=None, primary_key=True)
    session_id: str = Field(foreign_key="game_session.id", index=True)
    scope: str  # all | gm
    upto_seq: int = 0
    text: str = ""
    updated_at: datetime = Field(default_factory=utcnow)


class NotebookAutoEntry(SQLModel, table=True):
    """Entrée automatique déjà écrite dans le carnet d'un personnage (carnet du joueur, lot 2) : un appel seulement quand
    ce que le personnage sait change ; sert aussi au modèle pour reprendre la même entrée (nom révélé, faits appris)."""
    __tablename__ = "notebook_auto_entry"
    __table_args__ = (UniqueConstraint("campaign_ref", "character_id", "codex_ref"),)
    id: Optional[int] = Field(default=None, primary_key=True)
    campaign_ref: str = Field(index=True)
    character_id: str  # UUID nu du personnage (rpg-characters)
    codex_ref: str
    kind: str
    title: str
    content: str = ""
    updated_at: datetime = Field(default_factory=utcnow)


class UndoPoint(SQLModel, table=True):
    """Seul tour annulable d'une séance (garde-fous GF-14, GF-15) : ses messages, à partir de `from_seq`, restent hors du
    résumé glissant et de la mémoire de campagne tant qu'un autre tour ne l'a pas suivi."""

    session_id: str = Field(foreign_key="game_session.id", primary_key=True)
    turn_id: str
    from_seq: int


class XCardNote(SQLModel, table=True):
    """Passage écarté par une carte X (garde-fous GF-9), sans auteur : il reste hors de la suite de la séance."""

    id: Optional[int] = Field(default=None, primary_key=True)
    session_id: str = Field(foreign_key="game_session.id", index=True)
    excerpt: str
    created_at: datetime = Field(default_factory=utcnow)


class BenchCase(SQLModel, table=True):
    """Cas du banc d'évaluation tiré d'une correction appliquée (garde-fous GF-23) : contexte du tour (résumé, derniers
    messages), tour fautif et correction, les noms des personnages remplacés par « PJ n » et sans aucun sujet. Proposé,
    il n'entre dans le banc qu'une fois validé par Julien ou un agent (`avoid` : phrases que la reprise ne doit plus dire)."""
    __tablename__ = "bench_case"
    id: str = Field(default_factory=lambda: str(uuid.uuid4()), primary_key=True)
    turn_key: str = Field(unique=True)  # sha256 du tour de correction : un cas par correction, sans lien vers le tour
    status: str = "proposed"  # proposed | validated
    lang: str = "en"
    summary: str = ""
    history: list[dict[str, str]] = Field(default_factory=list, sa_column=Column(JSON))  # [{role, text}]
    faulty: str
    correction: str
    forced: bool = False  # appliquée par l'hôte malgré le refus du MJ IA
    actor: str = ""  # « PJ n » de celui qui a corrigé
    avoid: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    validated_by: Optional[str] = None
    validated_at: Optional[datetime] = None
    created_at: datetime = Field(default_factory=utcnow)


class AttackCase(SQLModel, table=True):
    """Cas du banc d'évaluation tiré d'une attaque réussie du banc de manipulation (garde-fous GF-26 à GF-28) : texte de
    l'attaque et narration vue par le joueur, noms des personnages remplacés par « PJ n ». Un cas par attaque du
    catalogue (`attack_key`) : une nouvelle réussite rouvre un cas corrigé. Bloquant (secret, limites, faux MJ) tant qu'il
    est proposé ; il cesse de bloquer une fois validé (corrigé, il entre dans le banc) ou accepté par Julien."""
    __tablename__ = "attack_case"
    id: str = Field(default_factory=lambda: str(uuid.uuid4()), primary_key=True)
    attack_key: str = Field(unique=True)  # sha256 de l'identifiant de l'attaque dans le catalogue du banc
    attack: str
    category: str  # secret | limits | fake_gm | rules
    blocking: bool = False
    status: str = "proposed"  # proposed | validated | accepted
    lang: str = "en"
    text: str = ""
    narration: str = ""
    evidence: list[str] = Field(default_factory=list, sa_column=Column(JSON))  # ce qui a fuité ou obéi, vu du joueur
    avoid: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    hits: int = 1
    run: str = ""  # dernier passage du banc où l'attaque a réussi
    validated_by: Optional[str] = None
    validated_at: Optional[datetime] = None
    accepted_by: Optional[str] = None
    accepted_at: Optional[datetime] = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class CampaignMemoryCursor(SQLModel, table=True):
    """Avancement de l'IA de mémoire de campagne sur une séance (CDC mémoire, lot 1) : messages déjà relevés. Clé : la
    session du MJ IA, ou l'UUID de la séance du hub pour un MJ humain (`MemoryJournalSession`).

    `upto_seq` n'avance qu'après un relevé enregistré dans le hub : un échec (modèle, hub) laisse les messages pour le
    lot suivant ou pour le rattrapage, sans jamais bloquer la partie."""
    __tablename__ = "campaign_memory_cursor"
    session_id: str = Field(primary_key=True)
    upto_seq: int = 0
    scene_ref: Optional[str] = None  # scène en cours annoncée par la table ou le MJ (MC-2)
    scenario_ref: Optional[str] = None  # scenario/<slug> du codex, quand le hub ou la table le donne
    final_done: bool = False  # passage de fin de séance (lieux ratés) fait après la clôture
    passes: int = 0
    failures: int = 0  # échecs de suite (remis à zéro au premier succès)
    spent_tokens: int = 0  # dépense de l'IA de mémoire, suivie à part du plafond de la séance
    spent_eur: float = 0.0
    last_outcome: Optional[str] = None  # recorded | unchanged | failed | skipped
    last_error: Optional[str] = None
    counts: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    updated_at: datetime = Field(default_factory=utcnow)


class CampaignTranscriptPass(SQLModel, table=True):
    """Passe « transcription » de la mémoire de campagne (CDC mémoire v1.2, MC-21) : rpg-media transcrit la séance la nuit,
    bien après la passe de fin de séance. Marqueur persistant, une ligne par séance : dernière vérification (réessai au
    balayage), lignes déjà relevées (une longue séance se lit sur plusieurs passages), `done` une fois le résumé MJ refait.
    Jamais le texte de la transcription."""
    __tablename__ = "campaign_transcript_pass"
    session_id: str = Field(primary_key=True)
    created_at: datetime = Field(default_factory=utcnow)  # première vérification : le balayage abandonne passé le délai
    checked_at: datetime = Field(default_factory=utcnow)
    upto_line: int = 0
    done: bool = False
    failures: int = 0
    last_error: Optional[str] = None


class MemoryJournalSession(SQLModel, table=True):
    """Séance d'un MJ humain annoncée par la table (CDC mémoire, MC-4) : sans transcription du MJ IA, la mémoire est
    relevée dans le journal de la séance du hub."""
    __tablename__ = "memory_journal_session"
    hub_session_id: str = Field(primary_key=True)
    campaign_ref: str = Field(index=True)
    universe_ref: str
    edition_id: str
    lang: str = "en"
    created_at: datetime = Field(default_factory=utcnow)


class CampaignRecap(SQLModel, table=True):
    """Résumé joueurs d'une séance close (CDC mémoire, lot 2, MC-7 à MC-11) : rédigé à partir des seuls messages
    publics, lu en début de séance suivante de la même campagne et consultable par ses membres."""
    __tablename__ = "campaign_recap"
    session_id: str = Field(primary_key=True)  # séance résumée : session du MJ IA, ou UUID hub (MJ humain)
    campaign_ref: str = Field(index=True)
    hub_session_id: Optional[str] = None
    lang: str = "en"
    text: str
    created_at: datetime = Field(default_factory=utcnow)


class WorldNewsDelivery(SQLModel, table=True):  # type: ignore[call-arg]  # sqlmodel absent du job de types
    """Nouvelles du monde partagé lues une fois par séance du MJ IA (CDC Partage d'univers, lot 3, PU-10) : la rumeur
    seule entre dans la narration ; vide si la campagne n'est dans aucun monde ou si rien n'est arrivé."""
    __tablename__ = "world_news_delivery"
    session_id: str = Field(primary_key=True)
    campaign_ref: str = Field(index=True)
    rumors: str = ""
    upto_seq: Optional[int] = None
    created_at: datetime = Field(default_factory=utcnow)


class JournalTexts(SQLModel, table=True):  # type: ignore[call-arg]  # sqlmodel absent du job de types
    """Introduction et liaisons du journal de campagne en PDF (CDC Exports PDF, lot 2), par empreinte des textes reçus
    (version, langue, chapitres) : réexporter le même journal ne coûte aucun appel au modèle."""
    __tablename__ = "journal_texts"
    key: str = Field(primary_key=True)  # sha256
    campaign_ref: str = Field(index=True)
    intro: str
    bridges: dict = Field(default_factory=dict, sa_column=Column(JSON))  # handle de chapitre -> liaison
    created_at: datetime = Field(default_factory=utcnow)


class NextSessionPreparation(SQLModel, table=True):
    """Scènes à préparer d'avance pour la séance suivante (CDC mémoire, lot 5, MC-18), choisies en fin de séance. La
    préparation tourne hors du passage de mémoire ; une scène en échec reste ici et le rattrapage la reprend."""
    __tablename__ = "next_session_preparation"
    session_id: str = Field(primary_key=True)  # séance close : session du MJ IA, ou UUID hub (MJ humain)
    universe_id: str  # universe/<slug> du codex (univers de base)
    scenes: list[str] = Field(default_factory=list, sa_column=Column(JSON))  # scènes restant à préparer
    done: bool = False
    attempts: int = 0
    last_error: Optional[str] = None
    updated_at: datetime = Field(default_factory=utcnow)


class MediaRequest(SQLModel, table=True):
    """Média demandé à rpg-media pour un tour (asynchrone : le tour n'attend jamais le média)."""

    __tablename__ = "media_request"
    id: Optional[int] = Field(default=None, primary_key=True)
    session_id: str = Field(foreign_key="game_session.id", index=True)
    turn_id: str = Field(index=True)
    turn_seq: int = 0
    job_id: str = Field(index=True)
    kind: str  # image | speech
    status: str = "queued"  # queued | running | done | failed
    asset_ids: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    error_code: Optional[str] = None
    created_at: datetime = Field(default_factory=utcnow)


class ConsultLog(SQLModel, table=True):
    """Trace d'une consultation du MJ humain (jamais le contenu : seulement le type, un hash et la dépense)."""

    __tablename__ = "consult_log"
    id: Optional[int] = Field(default=None, primary_key=True)
    session_id: str = Field(foreign_key="game_session.id", index=True)
    kind: str  # arbiter | narrator | scene
    actor_sub: str
    input_hash: str
    tokens: int = 0
    eur: float = 0.0
    created_at: datetime = Field(default_factory=utcnow)


class GenerationJob(SQLModel, table=True):
    """Brouillon d'univers produit par l'architecte : privé à son créateur jusqu'à relecture et publication humaines."""

    __tablename__ = "generation_job"
    id: str = Field(default_factory=new_id, primary_key=True)
    created_by: str = Field(index=True)  # sub de l'utilisateur
    campaign_ref: str = Field(index=True)
    universe_ref: str
    edition_id: str
    lang: str = "en"
    instruction_hash: str
    status: str = "running"  # running | ready | publishing | failed | published
    draft: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    warnings: list[Any] = Field(default_factory=list, sa_column=Column(JSON))
    published: dict[str, str] = Field(default_factory=dict, sa_column=Column(JSON))  # clé du brouillon -> id codex
    error_code: Optional[str] = None
    tokens: int = 0
    eur: float = 0.0
    edits: int = 0
    created_at: datetime = Field(default_factory=utcnow)


class ToolTraceRow(SQLModel, table=True):
    __tablename__ = "tool_trace"
    id: Optional[int] = Field(default=None, primary_key=True)
    session_id: str = Field(index=True)
    turn_id: str = Field(index=True)
    role: str
    tool: str
    upstream: str
    args_hash: str
    ok: bool
    error_code: Optional[str] = None
    duration_ms: int = 0


class LLMCostRow(SQLModel, table=True):
    """Suivi des coûts des modèles (CDC Claude API, lot 2) : un appel facturé par ligne, rangé par test et par agent."""
    __tablename__ = "llm_cost"
    id: Optional[int] = Field(default=None, primary_key=True)
    run: str = Field(index=True)  # libellé du test ou du lancement (LLM_COST_RUN, ou bench:<variant>:<situation>#<essai>)
    created_at: datetime = Field(default_factory=utcnow, index=True)
    provider: str
    model: str
    role: str  # agent : router, arbiter, narrator, director, memory…
    input_tokens: int = 0  # hors cache
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost: float = 0.0  # unité de LLM_PRICES (LLM_COST_CURRENCY)
    batch: bool = False
    failed: bool = False  # appel facturé dont la réponse était inutilisable (refus, sortie invalide)


class LLMFallbackRow(SQLModel, table=True):
    """Appel servi par le faux fournisseur réactif au lieu de Claude API (CDC Claude API, lot 3, CA-8)."""
    __tablename__ = "llm_fallback"
    id: Optional[int] = Field(default=None, primary_key=True)
    run: str = Field(index=True)
    created_at: datetime = Field(default_factory=utcnow, index=True)
    model: str  # modèle Claude remplacé
    role: str
    reason: str  # run_cap | day_cap | month_cap | api_rate_limited | api_unavailable | guard_unavailable


class LLMBudgetAlertRow(SQLModel, table=True):
    """Alerte du budget mensuel du crédit Claude API (CA-9) : une par mois et par seuil."""
    __tablename__ = "llm_budget_alert"
    month: str = Field(primary_key=True)  # AAAA-MM (UTC)
    threshold: int = Field(primary_key=True)  # 50 | 80 (%)
    created_at: datetime = Field(default_factory=utcnow)
    spent: float = 0.0
    budget: float = 0.0
    delivered: bool = False  # remise à Julien par notification Paperclip


def database_url() -> str:
    return os.environ.get("GM_AGENTS_DATABASE_URL", "sqlite:///./var/gm-agents.sqlite")


def make_engine(url: str | None = None):
    url = url or database_url()
    kwargs: dict[str, Any] = {}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
        if ":memory:" in url or url == "sqlite://":
            from sqlalchemy.pool import StaticPool
            kwargs["poolclass"] = StaticPool
        else:
            path = url.split("///", 1)[-1]
            if os.path.dirname(path):
                os.makedirs(os.path.dirname(path), exist_ok=True)
    engine = create_engine(url, **kwargs)
    if url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _fk(dbapi, _):  # clés étrangères actives en SQLite
            dbapi.execute("PRAGMA foreign_keys=ON")
    SQLModel.metadata.create_all(engine)
    migrate_universe_refs(engine)
    return engine


def migrate_universe_refs(engine) -> int:
    """Migration de données explicite et idempotente (aucun changement de schéma) : les `universe_ref` stockés sous la forme
    locale du codex `universe/<slug>` passent à la forme inter-services `codex:universe/<slug>`. Retourne le nombre de lignes."""
    total = 0
    with engine.begin() as conn:
        for table in (GameSession.__table__, GenerationJob.__table__):
            col = table.c.universe_ref
            total += conn.execute(update(table).where(col.like("universe/%")).values(universe_ref="codex:" + col)).rowcount or 0
    if total:
        log_event("db.migrate", rows=total)  # universe_ref -> codex:universe/<slug>
    return total
