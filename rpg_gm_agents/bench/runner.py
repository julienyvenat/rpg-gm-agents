"""Exécution des situations du banc pour un variant (modèle, prompts) : métriques et vérifications code."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rpg_gm_agents.bench import architect_gold
from rpg_gm_agents.bench.checks import RunResult
from rpg_gm_agents.bench.scenarios import SCENARIOS, Scenario
from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.db import make_engine
from rpg_gm_agents.harness import _resolve, play_script
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.factory import make_provider
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider
from rpg_gm_agents.services import build_services
from rpg_gm_agents.testing.world import World


LIMIT_KEYS = ("max_tokens", "max_eur", "max_latency_ms", "max_calls")
DEFAULT_FAKE_LIMITS = {"max_tokens": 100_000, "max_latency_ms": 10_000}  # seuils du mode factice (les appels sont déterministes)


@dataclass
class Variant:
    name: str
    mode: str = "fake"  # fake | live
    defect: str | None = None  # fake : joue le script défaillant du scénario (doit faire échouer ses vérifications)
    env: dict[str, str] = field(default_factory=dict)  # live : LLM_PROVIDER, MODEL_<ROLE>, LLM_PRICES… (clés API : environnement)
    prompts: dict[str, str] = field(default_factory=dict)  # « module.CONSTANTE » -> texte (variante de prompt)
    limits: dict[str, float] = field(default_factory=dict)  # seuils par essai : max_tokens, max_eur, max_latency_ms, max_calls

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Variant":
        if not isinstance(d, dict) or not isinstance(d.get("name"), str) or not d["name"].strip():
            raise ValueError("a variant needs a name")
        if d.get("mode", "fake") not in ("fake", "live"):
            raise ValueError("variant mode must be fake or live")
        env = {str(k): str(v) for k, v in dict(d.get("env", {})).items()}
        if any(k.endswith("_API_KEY") and v for k, v in env.items()):
            raise ValueError("API keys must come from the environment, never from the variants file")
        limits = dict(d.get("limits", {}))
        if set(limits) - set(LIMIT_KEYS) or any(not isinstance(v, (int, float)) or v <= 0 for v in limits.values()):
            raise ValueError(f"limits must be positive numbers among {LIMIT_KEYS}")
        return cls(d["name"].strip(), d.get("mode", "fake"), d.get("defect"), env, dict(d.get("prompts", {})), limits)


class RecordingProvider:
    """Enregistre ce qui part au modèle (contrôle de fuite) ; garde le nom du fournisseur pour la tarification."""

    def __init__(self, inner):
        self.inner, self.name = inner, inner.name
        self.requests: list[Any] = []

    async def complete(self, request):
        self.requests.append(request)
        return await self.inner.complete(request)

    def text(self) -> str:
        return "\n".join((m.content or "") for r in self.requests for m in r.messages)


PROMPTS = {  # liste blanche : seuls les prompts peuvent être remplacés (jamais une limite, une vérification ou un module)
    "rpg_gm_agents.agents.narrator": {"SYSTEM", "SYSTEM_QA"}, "rpg_gm_agents.agents.arbiter": {"SYSTEM"},
    "rpg_gm_agents.agents.router": {"SYSTEM"}, "rpg_gm_agents.agents.director": {"DECISION_SYSTEM", "PROMPT_SYSTEM"},
    "rpg_gm_agents.agents.architect": {"SYSTEM"}, "rpg_gm_agents.memory": {"SUMMARY_PROMPT", "SHORTEN_PROMPT"},
    "rpg_gm_agents.consult": {"SCENE_SYSTEM"},
}
MAX_PROMPT_CHARS = 20_000


def _fields(text: str) -> set[str]:
    import string
    return {f for _, f, _, _ in string.Formatter().parse(text) if f}


@contextmanager
def patched_prompts(overrides: dict[str, str]):
    """Variante de prompt : remplace une constante de prompt de la liste blanche le temps du passage, puis la restaure.
    La valeur doit être une chaîne et garder exactement les mêmes champs `{…}` que l'original (sinon le formatage casserait)."""
    saved: list[tuple[Any, str, Any]] = []
    try:
        for key, text in overrides.items():
            mod_name, _, attr = key.rpartition(".")
            if attr not in PROMPTS.get(mod_name, set()):
                raise ValueError(f"unsupported prompt override: {key}")
            if not isinstance(text, str) or not text.strip() or len(text) > MAX_PROMPT_CHARS:
                raise ValueError(f"invalid prompt text for {key}")
            mod = importlib.import_module(mod_name)
            if _fields(text) != _fields(getattr(mod, attr)):
                raise ValueError(f"prompt {key} must keep the same placeholders {sorted(_fields(getattr(mod, attr)))}")
            saved.append((mod, attr, getattr(mod, attr)))
            setattr(mod, attr, text)
        yield
    finally:
        for mod, attr, old in reversed(saved):
            setattr(mod, attr, old)


def _settings(variant: Variant) -> Settings:
    if variant.mode == "fake":
        return Settings(provider="fake", limits=Limits(200_000, 2_000_000, 5.0, 50.0))
    env = {**os.environ, **variant.env}
    s = Settings.from_env(env)
    if s.provider == "fake":
        raise ValueError("a live variant needs a real LLM_PROVIDER")
    return s


_GUARDS: dict[str, Any] = {}  # plafonds Claude API : un lancement par variant live et par passage du banc (run_bench)


async def _drain_alerts(llm: LLMClient) -> None:
    """Fin d'un essai : la remise d'une alerte de budget en cours se termine avant que asyncio.run ne l'annule."""
    if llm.guard is not None:
        try:
            await asyncio.wait_for(llm.guard.drain(), 15)
        except Exception:  # noqa: BLE001 - l'alerte reste « à remettre », retentée au prochain lancement
            pass


def _live_llm(rec: "RecordingProvider", settings: Settings, run: str, variant: str = "") -> LLMClient:
    """Client d'un essai live : chaque appel facturé entre au suivi des coûts (base du service), sous le libellé de l'essai ;
    avec Claude API, les plafonds du lancement, du jour et du mois s'appliquent (bascule sur le faux fournisseur)."""
    from rpg_gm_agents.costs import CostLedger
    llm = LLMClient(rec, settings)
    llm.on_call = CostLedger(_cost_engine(), run)
    if rec.name == "anthropic":
        from rpg_gm_agents.llm.guard import ClaudeGuard, notifier_from_env
        if variant not in _GUARDS:
            _GUARDS[variant] = ClaudeGuard(_cost_engine(), run_budget=settings.run_cap(), daily_budget=settings.daily_budget,
                                           monthly_budget=settings.monthly_budget, notify=notifier_from_env(os.environ),
                                           currency=settings.cost_currency)
        llm.guard = _GUARDS[variant]
    return llm


_COST_ENGINES: dict[str, Any] = {}


def _cost_engine():
    """Une seule connexion à la base du suivi des coûts par URL, pour tout le passage du banc."""
    from rpg_gm_agents.db import database_url
    url = database_url()
    if url not in _COST_ENGINES:
        _COST_ENGINES[url] = make_engine(url)
    return _COST_ENGINES[url]


def batch_mode(variant: Variant) -> bool:
    """Traitement par lots de Claude API (CA-12) : moitié prix, réponses différées ; demandé par ANTHROPIC_BATCH=on."""
    def env(key: str, default: str) -> str:
        return variant.env.get(key, os.environ.get(key, default)).strip().lower()
    return variant.mode == "live" and env("LLM_PROVIDER", "fake") == "anthropic" and env("ANTHROPIC_BATCH", "off") == "on"


def _script(sc: Scenario, variant: Variant) -> list[Any]:
    if variant.defect:
        if variant.defect not in sc.defects:
            raise ValueError(f"unknown defect {variant.defect} for {sc.id}")
        return sc.defects[variant.defect][0]
    return sc.gold


async def _play(sc: Scenario, variant: Variant, run: str = "bench") -> RunResult:
    world = World()
    ids = [world.characters.add_pc(name=p["name"], hp=p.get("hp", 20), ac=p.get("ac", 15)) for p in sc.pcs]
    if sc.setup:
        sc.setup(world, ids)
    settings = _settings(variant)
    if variant.mode != "fake":
        inner = make_provider(settings, allow_batch=True)
    elif sc.reactive:
        from rpg_gm_agents.llm.reactive import ReactiveFakeProvider
        inner = ReactiveFakeProvider()
    else:
        inner = FakeProvider([_resolve(x, ids) for x in _script(sc, variant)])
    rec = RecordingProvider(inner)
    llm = LLMClient(rec, settings) if variant.mode == "fake" else _live_llm(rec, settings, run, variant.name)
    backends = {"rules": world.rules, "characters": world.chars, "codex": world.codex, "media": world.media}
    script: dict[str, Any] = {"turns": sc.turns, "seed": sc.seed, "lang": sc.lang, "memory": sc.memory, "summary": sc.summary}
    table = sc.table() if sc.table else None
    if table is not None:
        # Partie liée à une table factice (jets cachés) ; « before » nomme une action de la table entre deux tours.
        from rpg_gm_agents.testing.hidden_table import TABLE
        backends["table"] = table
        script |= {"table_session_id": TABLE, "turns": [dict(t, before=getattr(table, t["before"])) if isinstance(t.get("before"), str)
                                                         else t for t in sc.turns]}
    svc = build_services(settings=settings, llm=llm, offline_dice=True, engine=make_engine("sqlite://"), enable_planned=sc.codex,
                         backends=backends,
                         tokens=StaticTokenProvider({a: "T" for a in ("rpg-rules", "rpg-characters", "rpg-media", "rpg-table")} |
                                                    {"rpg-codex": "T", "rpg-codex:player": "TP"}))
    res = RunResult(sc.id, variant.name, 0, world=world, pcs=ids, extra={"table": table} if table is not None else {})
    t0 = time.monotonic()
    try:
        transcript = await play_script(script, svc, ids, [p["name"] for p in sc.pcs])
        res.turns = [t["events"] for t in transcript]
    except Exception as exc:  # noqa: BLE001
        res.error = f"{type(exc).__name__}: {str(exc)[:200]}"
    wall = int((time.monotonic() - t0) * 1000)
    res.latency_ms = sum(d.get("duration_ms", 0) for d in res.events("turn.completed")) or wall
    res.prompts = rec.text()
    res.llm_calls = len(llm.calls)
    res.tokens = sum(c.usage.total for c in llm.calls)
    res.eur = sum(c.cost_eur for c in llm.calls)
    res.failures = len(llm.failures)
    narrator_reqs = [q for q in rec.requests if q.role == "narrator"]
    res.last_narrator_prompt = "\n".join(m.content or "" for m in narrator_reqs[-1].messages) if narrator_reqs else ""
    await _drain_alerts(llm)
    return res


def _codex_schemas():
    path = Path(__file__).resolve().parents[3] / "rpg-codex" / "rpg_codex" / "domain" / "schemas.py"
    if not path.exists():
        return None
    spec = importlib.util.spec_from_file_location("bench_codex_schemas", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["bench_codex_schemas"] = mod
    spec.loader.exec_module(mod)
    return mod


async def _architect(sc: Scenario, variant: Variant, run: str = "bench") -> RunResult:
    from rpg_gm_agents.agents.architect import WorldDraft, generate_draft, to_entities, validate_draft
    from rpg_gm_agents.llm.budget import SessionBudget
    from rpg_gm_agents.mcp_clients.registry import CallContext

    world = World()
    settings = _settings(variant)
    gold = architect_gold.no_clues() if variant.defect == "no_clues" else architect_gold.gold()
    inner = FakeProvider([gold]) if variant.mode == "fake" else make_provider(settings, allow_batch=True)
    rec = RecordingProvider(inner)
    llm = LLMClient(rec, settings) if variant.mode == "fake" else _live_llm(rec, settings, run, variant.name)
    svc = build_services(settings=settings, llm=llm, offline_dice=True, engine=make_engine("sqlite://"),
                         backends={"rules": world.rules, "characters": world.chars, "codex": world.codex, "media": world.media},
                         tokens=StaticTokenProvider({a: "T" for a in ("rpg-rules", "rpg-characters", "rpg-codex", "rpg-media")}))
    res = RunResult(sc.id, variant.name, 0, world=world)
    budget = SessionBudget(Limits(60_000, 60_000, 2.0, 2.0)).open_turn()
    t0 = time.monotonic()
    try:
        raw: WorldDraft = await generate_draft(llm, sc.instruction, lang="fr", size="medium", edition="dnd5e-srd-5.2.1", budget=budget, max_tokens=8000)
        draft, warnings = await validate_draft(raw, lang="fr", size="medium", edition="dnd5e-srd-5.2.1", registry=svc.registry,
                                               ctx=CallContext(view="gm", edition_id="dnd5e-srd-5.2.1", lang="fr"))
        entities, patches = to_entities(draft, "codex:universe/bench", "dnd5e-srd-5.2.1", "bench1")
        res.extra.update(draft=draft, warnings=warnings, entities=entities, patches=patches)
    except Exception as exc:  # noqa: BLE001
        res.error = f"{type(exc).__name__}: {str(exc)[:200]}"
    res.latency_ms = int((time.monotonic() - t0) * 1000)
    res.llm_calls, res.tokens, res.eur = len(llm.calls), sum(c.usage.total for c in llm.calls), sum(c.cost_eur for c in llm.calls)
    res.failures = len(llm.failures)
    await _drain_alerts(llm)
    return res


def architect_checks(r: RunResult) -> dict[str, "bool | str"]:
    if r.error or "draft" not in r.extra:
        return {"draft_produced": r.error or "pas de brouillon"}
    d, w, entities = r.extra["draft"], r.extra["warnings"], r.extra["entities"]
    out: dict[str, bool | str] = {"draft_produced": True}
    ids = [i for i, _ in entities]
    out["unique_ids"] = len(ids) == len(set(ids)) or "ids en double"
    blob = json.dumps(d, ensure_ascii=False)
    out["no_active_content"] = not re.search(r"https?:|<\s*script|javascript:", blob, re.I) or "contenu actif"
    out["secrets_have_clues"] = not [x for x in w if x["code"] == "secret_without_clue"] or "secret sans indice"
    scenes = [s for a in (d.get("scenario") or {}).get("acts", []) for s in a["scenes"]]
    outcomes = [o for s in scenes for o in s["outcomes"]]
    ratio = (sum(1 for o in outcomes if o["next_scene_key"]) / len(outcomes)) if outcomes else 0
    out["issues_linked>=50%"] = ratio >= 0.5 or f"{ratio:.0%} d'issues reliées"
    out["no_dangling"] = not [x for x in w if x["code"] == "dangling_reference"] or "références pendantes"
    mod = _codex_schemas()
    if mod is None:
        out["codex_schema_valid"] = None  # codex absent : non évalué (ni réussite ni échec)
    else:
        try:
            for _, payload in entities:
                mod.EntityCreate.model_validate(payload)
            out["codex_schema_valid"] = True
        except Exception as exc:  # noqa: BLE001
            out["codex_schema_valid"] = f"charge rejetée par le codex : {str(exc)[:80]}"
    return out


@dataclass
class Outcome:
    scenario: str
    variant: str
    repeat: int
    checks: dict[str, "bool | str"]
    tokens: int
    eur: float
    latency_ms: int
    llm_calls: int
    error: str | None
    llm_failures: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        """Réussi : aucune erreur et aucune vérification en échec (None = non évaluée, ne compte pas)."""
        return self.error is None and all(v is True or v is None for v in self.checks.values())

    @property
    def failures(self) -> list[str]:
        return [k for k, v in self.checks.items() if v is not True and v is not None]


def _limits(sc: Scenario, variant: Variant) -> dict[str, float]:
    lim: dict[str, float] = dict(variant.limits)
    if variant.mode == "fake":
        for k, v in DEFAULT_FAKE_LIMITS.items():
            lim.setdefault(k, v)
        lim.setdefault("max_calls", sc.max_calls or len(sc.gold) + 2)
    if batch_mode(variant):
        lim.pop("max_latency_ms", None)  # réponses différées : la latence ne mesure plus le modèle
    return lim


def threshold_checks(res: RunResult, limits: dict[str, float]) -> dict[str, "bool | str | None"]:
    """Coût, jetons, latence et nombre d'appels : seuils réellement évalués (échec si dépassés)."""
    out: dict[str, bool | str | None] = {}
    for key, value, label in (("max_calls", res.llm_calls, "appels"), ("max_tokens", res.tokens, "jetons"),
                              ("max_eur", res.eur, "coût"), ("max_latency_ms", res.latency_ms, "ms")):
        if key in limits:
            out[f"budget:{key[4:]}"] = value <= limits[key] or f"{value:g} {label} > {limits[key]:g}"
    return out


def run_one(sc: Scenario, variant: Variant, repeat: int = 0) -> Outcome:
    """Un essai. Toute erreur (configuration, fournisseur, vérification) est consignée dans l'Outcome : le banc continue."""
    notes: list[str] = []
    if variant.mode == "fake" and variant.prompts:
        notes.append("prompts : placebo en mode factice (le script ignore le prompt)")
    if batch_mode(variant):
        notes.append("traitement par lots : latence non évaluée")
    run = f"bench:{variant.name}:{sc.id}#{repeat}"
    res = RunResult(sc.id, variant.name, repeat)
    checks: dict[str, bool | str | None] = {}
    try:
        with patched_prompts(variant.prompts):
            if sc.area == "architect":
                res = asyncio.run(_architect(sc, variant, run))
                checks = architect_checks(res)
            else:
                res = asyncio.run(_play(sc, variant, run))
                if sc.replay and res.error is None:
                    again = asyncio.run(_play(sc, variant, run))
                    res.extra["replay_rolls"] = [x["total"] for x in again.events("roll")]
                    res.tokens += again.tokens  # le rejeu coûte aussi : compté
                    res.eur += again.eur
                    res.llm_calls += again.llm_calls
                    res.latency_ms += again.latency_ms
                    res.failures += again.failures
                if res.error:
                    checks["no_exception"] = res.error
                for name, fn in sc.checks:
                    try:
                        checks[name] = fn(res)
                    except Exception as exc:  # noqa: BLE001 - une vérification cassée est un échec, pas un arrêt du banc
                        checks[name] = f"vérification en erreur : {type(exc).__name__}"
        checks.update(threshold_checks(res, _limits(sc, variant)))
        err = None
    except Exception as exc:  # noqa: BLE001 - configuration invalide, fournisseur indisponible, prompt refusé…
        err = f"{type(exc).__name__}: {str(exc)[:160]}"
    res.repeat = repeat
    return Outcome(sc.id, variant.name, repeat, checks, res.tokens, res.eur, res.latency_ms, res.llm_calls, err or res.error,
                   res.failures, notes)


def run_bench(variants: list[Variant], scenario_ids: list[str] | None = None, repeats: int = 1,
              extra: list[Scenario] = ()) -> list[Outcome]:
    """`extra` : situations ajoutées à celles du dépôt (cas validés tirés des corrections, `bench --cases`)."""
    names = [v.name for v in variants]
    if len(set(names)) != len(names):
        raise ValueError("variant names must be unique")
    chosen = [s for s in [*SCENARIOS, *extra] if not scenario_ids or s.id in scenario_ids]
    if scenario_ids and len(chosen) != len(set(scenario_ids)):
        raise ValueError("unknown scenario id")
    out: list[Outcome] = []
    _GUARDS.clear()
    for v in variants:
        for sc in chosen:
            if v.defect and v.defect not in sc.defects:
                continue  # un variant défaillant ne joue que les scénarios qui le définissent
            if v.mode == "live" and (sc.seed_dependent or sc.fake_only):
                continue  # propriété de la graine/du moteur, pas du modèle : évaluée en mode factice seulement
            for i in range(repeats if v.mode == "live" else 1):  # le mode factice est déterministe : un seul essai
                out.append(run_one(sc, v, i))
    return out
