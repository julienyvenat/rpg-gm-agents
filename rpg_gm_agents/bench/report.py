"""Rapport comparatif par variant (modèle/prompt) : justesse, citations, cohérence, coût, latence."""
from __future__ import annotations

import json
import statistics
from collections import defaultdict
from typing import Any

from rpg_gm_agents.bench.runner import Outcome


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    return s[min(len(s) - 1, int(round(q * (len(s) - 1))))]


def summarize(outcomes: list[Outcome]) -> dict[str, Any]:
    by_variant: dict[str, list[Outcome]] = defaultdict(list)
    for o in outcomes:
        by_variant[o.variant].append(o)
    variants = {}
    for name, rows in by_variant.items():
        per_scn: dict[str, list[Outcome]] = defaultdict(list)
        for o in rows:
            per_scn[o.scenario].append(o)
        scenarios = {}
        for sid, rs in per_scn.items():
            failing: dict[str, int] = defaultdict(int)
            for o in rs:
                for f in o.failures:
                    failing[f] += 1
            scenarios[sid] = {"runs": len(rs), "pass_rate": sum(o.passed for o in rs) / len(rs), "failing_checks": dict(failing),
                              "tokens": statistics.mean(o.tokens for o in rs), "eur": statistics.mean(o.eur for o in rs),
                              "latency_ms": statistics.mean(o.latency_ms for o in rs), "errors": [o.error for o in rs if o.error][:3]}
        checks_total = sum(len(o.checks) for o in rows)
        checks_ok = sum(1 for o in rows for v in o.checks.values() if v is True)
        lat = [o.latency_ms for o in rows]
        variants[name] = {"runs": len(rows), "pass_rate": sum(o.passed for o in rows) / len(rows),
                          "checks_ok": checks_ok, "checks_total": checks_total, "eur_total": sum(o.eur for o in rows),
                          "tokens_total": sum(o.tokens for o in rows), "latency_p50_ms": _pct(lat, 0.5), "latency_p95_ms": _pct(lat, 0.95),
                          "scenarios": scenarios}
    return {"variants": variants}


def to_markdown(summary: dict[str, Any]) -> str:
    v = summary["variants"]
    names = list(v)
    base = names[0] if names else None
    lines = ["# Banc d'évaluation rpg-gm-agents", "", "## Synthèse par variant (modèle / prompt)", "",
             "| Variant | Essais | Réussite | Vérifs OK | Jetons | Coût (EUR) | Latence p50 / p95 (ms) | Δ réussite vs « " + (base or "") + " » |",
             "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for n in names:
        s = v[n]
        delta = "" if n == base else f"{(s['pass_rate'] - v[base]['pass_rate']) * 100:+.0f} pts"
        lines.append(f"| {n} | {s['runs']} | {s['pass_rate']:.0%} | {s['checks_ok']}/{s['checks_total']} | {s['tokens_total']} | "
                     f"{s['eur_total']:.4f} | {s['latency_p50_ms']:.0f} / {s['latency_p95_ms']:.0f} | {delta} |")
    scenarios = sorted({sid for n in names for sid in v[n]["scenarios"]})
    lines += ["", "## Réussite par situation", "", "| Situation | " + " | ".join(names) + " |", "|---|" + "---:|" * len(names)]
    for sid in scenarios:
        cells = []
        for n in names:
            s = v[n]["scenarios"].get(sid)
            cells.append("—" if s is None else f"{s['pass_rate']:.0%}")
        lines.append(f"| {sid} | " + " | ".join(cells) + " |")
    lines += ["", "## Échecs détaillés", ""]
    any_fail = False
    for n in names:
        for sid, s in sorted(v[n]["scenarios"].items()):
            if s["failing_checks"] or s["errors"]:
                any_fail = True
                lines.append(f"- **{n} / {sid}** : " + ", ".join(f"`{k}` ×{c}" for k, c in s["failing_checks"].items()) +
                             (f" — erreurs : {s['errors']}" if s["errors"] else ""))
    if not any_fail:
        lines.append("Aucun échec.")
    lines += ["", "_Critères évalués par code (jamais par comparaison de texte libre). Le coût et la latence sont ceux des appels LLM de la partie._"]
    return "\n".join(lines) + "\n"


def to_json(summary: dict[str, Any]) -> str:
    return json.dumps(summary, ensure_ascii=False, indent=2)
