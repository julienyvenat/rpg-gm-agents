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


@dataclass
class Variant:
    name: str
    mode: str = "fake"  # fake | live
    defect: str | None = None  # fake : joue le script défaillant du scénario (doit faire échouer ses vérifications)
    env: dict[str, str] = field(default_factory=dict)  # live : LLM_PROVIDER, MODEL_<ROLE>, <PROVIDER>_API_KEY, LLM_PRICES…
    prompts: dict[str, str] = field(default_factory=dict)  # « module.CONSTANTE » -> texte (variante de prompt)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Variant":
        if d.get("mode", "fake") not in ("fake", "live"):
            raise ValueError("variant mode must be fake or live")
        return cls(d["name"], d.get("mode", "fake"), d.get("defect"), dict(d.get("env", {})), dict(d.get("prompts", {})))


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


@contextmanager
def patched_prompts(overrides: dict[str, str]):
    """Variante de prompt : remplace des constantes de module (« rpg_gm_agents.agents.narrator.SYSTEM ») le temps du passage."""
    saved: list[tuple[Any, str, Any]] = []
    try:
        for key, text in overrides.items():
            mod_name, _, attr = key.rpartition(".")
            if not mod_name.startswith("rpg_gm_agents.") or not attr.isupper():
                raise ValueError(f"unsupported prompt override: {key}")
            mod = importlib.import_module(mod_name)
            if not hasattr(mod, attr):
                raise ValueError(f"unknown prompt: {key}")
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


def _script(sc: Scenario, variant: Variant) -> list[Any]:
    if variant.defect:
        if variant.defect not in sc.defects:
            raise ValueError(f"unknown defect {variant.defect} for {sc.id}")
        return sc.defects[variant.defect][0]
    return sc.gold


async def _play(sc: Scenario, variant: Variant) -> RunResult:
    world = World()
    ids = [world.characters.add_pc(name=p["name"], hp=p.get("hp", 20), ac=p.get("ac", 15)) for p in sc.pcs]
    if sc.setup:
        sc.setup(world, ids)
    settings = _settings(variant)
    inner = FakeProvider([_resolve(x, ids) for x in _script(sc, variant)]) if variant.mode == "fake" else make_provider(settings)
    rec = RecordingProvider(inner)
    llm = LLMClient(rec, settings)
    svc = build_services(settings=settings, llm=llm, engine=make_engine("sqlite://"), enable_planned=sc.codex,
                         backends={"rules": world.rules, "characters": world.chars, "codex": world.codex, "media": world.media},
                         tokens=StaticTokenProvider({a: "T" for a in ("rpg-rules", "rpg-characters", "rpg-media")} |
                                                    {"rpg-codex": "T", "rpg-codex:player": "TP"}))
    res = RunResult(sc.id, variant.name, 0, world=world, pcs=ids)
    t0 = time.monotonic()
    try:
        transcript = await play_script({"turns": sc.turns, "seed": sc.seed, "lang": "fr"}, svc, ids, [p["name"] for p in sc.pcs])
        res.turns = [t["events"] for t in transcript]
    except Exception as exc:  # noqa: BLE001
        res.error = f"{type(exc).__name__}: {str(exc)[:200]}"
    wall = int((time.monotonic() - t0) * 1000)
    res.latency_ms = sum(d.get("duration_ms", 0) for d in res.events("turn.completed")) or wall
    res.prompts = rec.text()
    res.llm_calls = len(llm.calls)
    res.tokens = sum(c.usage.total for c in llm.calls)
    res.eur = sum(c.cost_eur for c in llm.calls)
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


async def _architect(sc: Scenario, variant: Variant) -> RunResult:
    from rpg_gm_agents.agents.architect import WorldDraft, generate_draft, to_entities, validate_draft
    from rpg_gm_agents.llm.budget import SessionBudget
    from rpg_gm_agents.mcp_clients.registry import CallContext

    world = World()
    settings = _settings(variant)
    gold = architect_gold.no_clues() if variant.defect == "no_clues" else architect_gold.gold()
    inner = FakeProvider([gold]) if variant.mode == "fake" else make_provider(settings)
    rec = RecordingProvider(inner)
    llm = LLMClient(rec, settings)
    svc = build_services(settings=settings, llm=llm, engine=make_engine("sqlite://"),
                         backends={"rules": world.rules, "characters": world.chars, "codex": world.codex, "media": world.media},
                         tokens=StaticTokenProvider({a: "T" for a in ("rpg-rules", "rpg-characters", "rpg-codex", "rpg-media")}))
    res = RunResult(sc.id, variant.name, 0, world=world)
    budget = SessionBudget(Limits(60_000, 60_000, 2.0, 2.0)).open_turn()
    t0 = time.monotonic()
    try:
        raw: WorldDraft = await generate_draft(llm, sc.instruction, lang="fr", size="medium", edition="dnd5e-srd-5.2.1", budget=budget, max_tokens=8000)
        draft, warnings = await validate_draft(raw, lang="fr", size="medium", edition="dnd5e-srd-5.2.1", registry=svc.registry,
                                               ctx=CallContext(view="gm", edition_id="dnd5e-srd-5.2.1", lang="fr"))
        entities, patches = to_entities(draft, "universe/bench", "dnd5e-srd-5.2.1", "bench1")
        res.extra.update(draft=draft, warnings=warnings, entities=entities, patches=patches)
    except Exception as exc:  # noqa: BLE001
        res.error = f"{type(exc).__name__}: {str(exc)[:200]}"
    res.latency_ms = int((time.monotonic() - t0) * 1000)
    res.llm_calls, res.tokens, res.eur = len(llm.calls), sum(c.usage.total for c in llm.calls), sum(c.cost_eur for c in llm.calls)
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
        out["codex_schema_valid"] = True  # codex absent : non évalué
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

    @property
    def passed(self) -> bool:
        return self.error is None and all(v is True for v in self.checks.values())

    @property
    def failures(self) -> list[str]:
        return [k for k, v in self.checks.items() if v is not True]


def run_one(sc: Scenario, variant: Variant, repeat: int = 0) -> Outcome:
    with patched_prompts(variant.prompts):
        if sc.area == "architect":
            res = asyncio.run(_architect(sc, variant))
            checks = architect_checks(res)
        else:
            res = asyncio.run(_play(sc, variant))
            if sc.replay and res.error is None:
                again = asyncio.run(_play(sc, variant))
                res.extra["replay_rolls"] = [x["total"] for x in again.events("roll")]
            checks = {}
            if res.error:
                checks["no_exception"] = res.error
            for name, fn in sc.checks:
                try:
                    checks[name] = fn(res)
                except Exception as exc:  # noqa: BLE001 - une vérification cassée est un échec, pas un arrêt du banc
                    checks[name] = f"vérification en erreur : {type(exc).__name__}"
    res.repeat = repeat
    return Outcome(sc.id, variant.name, repeat, checks, res.tokens, res.eur, res.latency_ms, res.llm_calls, res.error)


def run_bench(variants: list[Variant], scenario_ids: list[str] | None = None, repeats: int = 1) -> list[Outcome]:
    chosen = [s for s in SCENARIOS if not scenario_ids or s.id in scenario_ids]
    if scenario_ids and len(chosen) != len(set(scenario_ids)):
        raise ValueError("unknown scenario id")
    out: list[Outcome] = []
    for v in variants:
        for sc in chosen:
            if v.defect and v.defect not in sc.defects:
                continue  # un variant défaillant ne joue que les scénarios qui le définissent
            for i in range(repeats if v.mode == "live" else 1):  # le mode factice est déterministe : un seul essai
                out.append(run_one(sc, v, i))
    return out
