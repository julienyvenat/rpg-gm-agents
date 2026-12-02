"""Suivi des coûts des modèles (CDC Claude API, lot 2 : CA-13, CA-14).

Chaque appel facturé devient une ligne `llm_cost` (test, agent, modèle, jetons dont cache, coût). Le rapport du mois donne,
pour chaque test, le détail par agent, puis le coût du mois et le reste du budget du crédit Claude API
(`rpg-gm-agents costs`).
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from sqlmodel import Session, select

from rpg_gm_agents.db import LLMCostRow
from rpg_gm_agents.llm.client import CallRecord

CLAUDE = "anthropic"  # le budget mensuel est celui du crédit Claude API (CA-1)
TOKENS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


class CostLedger:
    """`LLMClient.on_call` : écrit une ligne par appel facturé, sous le libellé du test en cours."""

    def __init__(self, engine, run: str):
        self.engine, self.run = engine, run

    def __call__(self, record: CallRecord) -> None:
        u = record.usage
        with Session(self.engine) as s:
            s.add(LLMCostRow(run=self.run, provider=record.provider, model=record.model, role=record.role,
                             input_tokens=u.input_tokens, output_tokens=u.output_tokens,
                             cache_read_tokens=u.cache_read_tokens, cache_write_tokens=u.cache_write_tokens,
                             cost=record.cost_eur, batch=u.batch, failed=record.failed))
            s.commit()


def _month_bounds(month: str) -> tuple[datetime, datetime]:
    start = datetime.strptime(month, "%Y-%m").replace(tzinfo=timezone.utc)
    end = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    return start, end


def current_month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def month_report(engine, month: str, *, budget: float, run: str | None = None) -> dict[str, Any]:
    start, end = _month_bounds(month)
    with Session(engine) as s:
        rows = s.exec(select(LLMCostRow).where(LLMCostRow.created_at >= start, LLMCostRow.created_at < end)
                      .order_by(LLMCostRow.created_at)).all()
    claude = sum(r.cost for r in rows if r.provider == CLAUDE)
    tests: dict[str, dict[str, Any]] = {}
    agents: dict[tuple[str, str, str], dict[str, Any]] = defaultdict(lambda: {"calls": 0, "cost": 0.0, **dict.fromkeys(TOKENS, 0)})
    for r in rows:
        if run is not None and r.run != run:
            continue
        t = tests.setdefault(r.run, {"run": r.run, "first": r.created_at.isoformat(), "calls": 0, "cost": 0.0,
                                     "failed": 0, **dict.fromkeys(TOKENS, 0), "agents": []})
        a = agents[(r.run, r.role, r.model)]
        for d in (t, a):
            d["calls"] += 1
            d["cost"] += r.cost
            for k in TOKENS:
                d[k] += getattr(r, k)
        t["failed"] += r.failed
    for (run_label, role, model), a in agents.items():
        tests[run_label]["agents"].append({"role": role, "model": model, **a})
    return {"month": month, "budget": budget, "claude_month_cost": claude, "budget_left": budget - claude,
            "month_cost": sum(r.cost for r in rows), "tests": list(tests.values())}


def render_report(rep: dict[str, Any], *, currency: str) -> str:
    def money(v: float) -> str:
        return f"{v:.4f}" if abs(v) < 1 else f"{v:.2f}"

    lines = [f"# Suivi des coûts des modèles — {rep['month']} ({currency})", "",
             "| Test | Agent | Modèle | Appels | Entrée | Sortie | Cache lu | Cache écrit | Coût |",
             "|---|---|---|---|---|---|---|---|---|"]
    for t in rep["tests"]:
        for a in sorted(t["agents"], key=lambda a: (a["role"], a["model"])):
            lines.append(f"| {t['run']} | {a['role']} | {a['model']} | {a['calls']} | {a['input_tokens']} | "
                         f"{a['output_tokens']} | {a['cache_read_tokens']} | {a['cache_write_tokens']} | {money(a['cost'])} |")
        failed = f" (dont {t['failed']} inutilisables)" if t["failed"] else ""
        lines.append(f"| **{t['run']}** | **total** | | {t['calls']}{failed} | {t['input_tokens']} | {t['output_tokens']} | "
                     f"{t['cache_read_tokens']} | {t['cache_write_tokens']} | **{money(t['cost'])}** |")
    if not rep["tests"]:
        lines.append("| (aucun appel facturé ce mois-ci) | | | | | | | | |")
    lines += ["", f"- Coût du mois, tous fournisseurs : {money(rep['month_cost'])} {currency}",
              f"- Coût du mois, crédit Claude API : {money(rep['claude_month_cost'])} {currency} "
              f"sur {money(rep['budget'])} {currency}",
              f"- Reste du budget : {money(rep['budget_left'])} {currency}"]
    return "\n".join(lines)
