"""Rapport comparatif par variant (modèle/prompt) : justesse, citations, cohérence, coût, latence, avec seuils évalués."""
from __future__ import annotations

import json
import statistics
from collections import defaultdict
from typing import Any

from rpg_gm_agents.bench.runner import Outcome


def percentile(values: list[float], q: float) -> float:
    """Percentile par interpolation linéaire (méthode « inclusive »)."""
    if not values:
        return 0.0
    s = sorted(values)
    pos = q * (len(s) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def _md(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def summarize(outcomes: list[Outcome]) -> dict[str, Any]:
    by_variant: dict[str, list[Outcome]] = defaultdict(list)
    for o in outcomes:
        by_variant[o.variant].append(o)
    variants: dict[str, Any] = {}
    for name, rows in by_variant.items():
        per_scn: dict[str, list[Outcome]] = defaultdict(list)
        for o in rows:
            per_scn[o.scenario].append(o)
        scenarios = {}
        for sid, rs in per_scn.items():
            failing: dict[str, dict[str, Any]] = {}
            for o in rs:
                for f in o.failures:
                    entry = failing.setdefault(f, {"count": 0, "message": ""})
                    entry["count"] += 1
                    entry["message"] = entry["message"] or str(o.checks[f])[:120]
            lat = [o.latency_ms for o in rs]
            scenarios[sid] = {"runs": len(rs), "passes": sum(o.passed for o in rs), "pass_rate": sum(o.passed for o in rs) / len(rs),
                              "failing_checks": failing, "tokens_mean": statistics.mean(o.tokens for o in rs),
                              "eur_mean": statistics.mean(o.eur for o in rs), "latency_mean_ms": statistics.mean(lat),
                              "latency_min_ms": min(lat), "latency_max_ms": max(lat),
                              "tokens_stdev": statistics.pstdev(o.tokens for o in rs) if len(rs) > 1 else 0.0,
                              "errors": [o.error for o in rs if o.error][:3], "llm_failures": sum(o.llm_failures for o in rs)}
        evaluated = [v for o in rows for v in o.checks.values() if v is not None]
        lat_all = [o.latency_ms for o in rows]
        variants[name] = {
            "runs": len(rows), "pass_rate": sum(o.passed for o in rows) / len(rows),
            "checks_ok": sum(1 for v in evaluated if v is True), "checks_total": len(evaluated),
            "checks_skipped": sum(1 for o in rows for v in o.checks.values() if v is None),
            "tokens_total": sum(o.tokens for o in rows), "tokens_per_run": statistics.mean(o.tokens for o in rows),
            "eur_total": sum(o.eur for o in rows), "eur_per_run": statistics.mean(o.eur for o in rows),
            "latency_p50_ms": percentile(lat_all, 0.5), "latency_p95_ms": percentile(lat_all, 0.95),
            "llm_failures": sum(o.llm_failures for o in rows),
            "thresholds_evaluated": sorted({k for o in rows for k in o.checks if k.startswith("budget:")}),
            "notes": sorted({n for o in rows for n in o.notes}), "scenarios": scenarios}
    return {"variants": variants}


def _common_pass_rate(summary: dict[str, Any], name: str, base: str) -> float | None:
    common = set(summary["variants"][name]["scenarios"]) & set(summary["variants"][base]["scenarios"])
    if not common:
        return None
    rate = lambda n: statistics.mean(summary["variants"][n]["scenarios"][s]["pass_rate"] for s in common)  # noqa: E731
    return rate(name) - rate(base)


def to_markdown(summary: dict[str, Any]) -> str:
    v = summary["variants"]
    names = list(v)
    base = names[0] if names else None
    lines = ["# Banc d'évaluation rpg-gm-agents", "", "## Synthèse par variant (modèle / prompt)", "",
             "| Variant | Essais | Réussite | Vérifs OK | Jetons / essai | EUR / essai | Latence p50 / p95 (ms) | Appels échoués | "
             f"Δ réussite vs « {_md(base or '')} » (situations communes) |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for n in names:
        s = v[n]
        d = None if n == base else _common_pass_rate(summary, n, base)
        delta = "" if n == base else ("—" if d is None else f"{d * 100:+.0f} pts")
        lines.append(f"| {_md(n)} | {s['runs']} | {s['pass_rate']:.0%} | {s['checks_ok']}/{s['checks_total']} | {s['tokens_per_run']:.0f} | "
                     f"{s['eur_per_run']:.4f} | {s['latency_p50_ms']:.0f} / {s['latency_p95_ms']:.0f} | {s['llm_failures']} | {delta} |")
    scenarios = sorted({sid for n in names for sid in v[n]["scenarios"]})
    lines += ["", "## Réussite par situation", "", "| Situation | " + " | ".join(_md(n) for n in names) + " |", "|---|" + "---:|" * len(names)]
    for sid in scenarios:
        cells = []
        for n in names:
            s = v[n]["scenarios"].get(sid)
            cells.append("—" if s is None else (f"{s['pass_rate']:.0%}" if s["runs"] == 1 else
                                                f"{s['pass_rate']:.0%} ({s['passes']}/{s['runs']})"))
        lines.append(f"| {sid} | " + " | ".join(cells) + " |")
    lines += ["", "## Échecs détaillés", ""]
    any_fail = False
    for n in names:
        for sid, s in sorted(v[n]["scenarios"].items()):
            if s["failing_checks"] or s["errors"]:
                any_fail = True
                lines.append(f"- **{_md(n)} / {sid}** : " + ", ".join(f"`{k}` ×{c['count']} ({_md(c['message'])})" for k, c in s["failing_checks"].items()) +
                             (f" — erreurs : {_md(str(s['errors']))}" if s["errors"] else ""))
    if not any_fail:
        lines.append("Aucun échec.")
    lines += ["", "## Seuils (coût, jetons, latence, appels)", ""]
    for n in names:
        th = v[n]["thresholds_evaluated"]
        lines.append(f"- {_md(n)} : " + (", ".join(f"`{t}`" for t in th) if th else "**aucun seuil défini** (coût et latence rapportés seulement)"))
    notes = [(n, note) for n in names for note in v[n]["notes"]]
    if notes:
        lines += ["", "## Avertissements", ""] + [f"- {_md(n)} : {_md(note)}" for n, note in notes]
    lines += ["", "_Critères évalués par code (jamais par comparaison de texte libre). Les vérifications « non évaluées » ne comptent ni en réussite ni en échec. "
              "Le coût et la latence sont ceux des appels LLM de la partie._"]
    return "\n".join(lines) + "\n"


def to_json(summary: dict[str, Any]) -> str:
    return json.dumps(summary, ensure_ascii=False, indent=2)
