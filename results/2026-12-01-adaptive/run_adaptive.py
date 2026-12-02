"""
Adaptive final run (2026-12-01): hardened agents on all 100 cells (10 tasks x 10 conditions).

  A. hardened claude-haiku-5-5  x 3 trials on every cell
  B. hardened claude-opus-4-8   x 1 trial  on every cell        (A and B run together)
  C. hardened claude-opus-4-8   x 2 more trials on each cell where Opus or Haiku did not pass

Budget gate: before C, the spend so far plus C's cost (priced from B's own measured
cost per trial) must stay under --budget, else it stops and says so. Writes per-agent
trace JSONL, compare.json, summary.json and the HTML report into OUT.

    python run_adaptive.py OUT [--budget 15]
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import sys
import tempfile
from pathlib import Path

from bench.a2_measure import hardened_llm_run_fn
from bench.compare import compare, render_comparison, run_cost
from bench.report import write_report
from bench.run import RunSummary, full_conditions, run_matrix
from bench.tasks import TASKS
from bench.view import trials_from_summary

HAIKU, OPUS = "claude-haiku-5-5", "claude-opus-4-8"
LABELS = {HAIKU: f"hardened Haiku ({HAIKU})", OPUS: f"hardened Opus ({OPUS})"}


async def _matrix(tasks, conds, trials, model, root):
    summary, _ = await run_matrix(tuple(tasks), tuple(conds), trials, root=root,
                                  run_fn=hardened_llm_run_fn(model=model))
    return summary


def _cost(summary) -> float:
    return run_cost(trials_from_summary(summary)) or 0.0


def _save(summary, path: Path) -> None:
    path.write_text(summary.trace_jsonl())


async def main(out: Path, budget: float) -> int:
    out.mkdir(parents=True, exist_ok=True)
    conds = full_conditions()
    by_name = {c.name: c for c in conds}
    with tempfile.TemporaryDirectory() as tmp:
        haiku, opus1 = await asyncio.gather(
            _matrix(TASKS, conds, 3, HAIKU, Path(tmp) / "haiku"),
            _matrix(TASKS, conds, 1, OPUS, Path(tmp) / "opus1"))
        _save(haiku, out / "haiku.trace.jsonl")
        _save(opus1, out / "opus.phase1.trace.jsonl")

        failed = sorted({(c.task_id, c.condition) for s in (haiku, opus1) for c in s.cells
                         if any(g.status != "passed" for g in c.grades)})
        spent = _cost(haiku) + _cost(opus1)
        per_opus = _cost(opus1) / max(opus1.planned, 1)
        projected = spent + 2 * len(failed) * per_opus
        print(f"phase A+B done: spent ${spent:.2f}; {len(failed)} cells need Opus reruns "
              f"-> projected total ${projected:.2f} (budget ${budget:.2f})", flush=True)
        if projected > budget:
            print("STOP: the reruns would take the run over budget; not running phase C.")
            return 2

        by_task: dict[str, list[str]] = {}
        for t, c in failed:
            by_task.setdefault(t, []).append(c)
        tasks = {t.id: t for t in TASKS}
        reruns = await asyncio.gather(*[
            _matrix((tasks[t],), [by_name[c] for c in cs], 2, OPUS, Path(tmp) / f"opus2-{t}")
            for t, cs in by_task.items()])

    grades = [g for c in opus1.cells for g in c.grades]
    grades += [dataclasses.replace(g, trial=g.trial + 1) for s in reruns for c in s.cells for g in c.grades]
    opus = RunSummary.from_cell_grades(grades)
    _save(opus, out / "opus.trace.jsonl")

    results = [(LABELS[OPUS], opus), (LABELS[HAIKU], haiku)]
    rows = compare(results)
    (out / "compare.json").write_text(json.dumps(rows, indent=2))
    total = sum(r["cost_usd"] or 0 for r in rows)
    write_report(opus, out / "report.html", agent=LABELS[OPUS], cost_usd=rows[0]["cost_usd"],
                 prelude=render_comparison(rows), title="Assay — agent comparison",
                 subtitle="10 tasks × 10 conditions · Haiku ×3 everywhere · Opus ×1, ×3 where either failed")

    def cells(s):
        return {(c.task_id, c.condition): c.grades for c in s.cells}

    oc, hc = cells(opus), cells(haiku)
    hardest = sorted(oc, key=lambda k: (sum(g.status == "passed" for g in oc[k] + hc[k]) / len(oc[k] + hc[k]), k))[:3]

    def fails(gs):
        names = [n for g in gs if g.grade for n, ok, _ in
                 ((r.name, r.passed, r.detail) for r in g.grade.results) if not ok]
        loops = sum(1 for g in gs if (g.trace or {}).get("final") == "loop")
        return sorted(set(names)), loops

    summary = {
        "date": "2026-12-01", "matrix": "10 tasks x 10 conditions (clean, 6 UI mutations, 3 one-shot faults)",
        "design": "Haiku x3 on all cells; Opus x1 on all cells, +2 trials on cells where either agent did not pass",
        "rerun_cells": len(failed), "total_cost_usd": round(total, 2),
        "agents": [{
            "agent": r["agent"], "planned": r["planned"], "passed": r["passed"],
            "pass_rate": r["pass_rate"], "cost_usd": r["cost_usd"],
            "cost_per_trial": (r["cost_usd"] or 0) / max(r["planned"], 1),
            "cells_with_3_trials": sum(1 for gs in cells(s).values() if len(gs) == 3),
            "pass3_cells": sum(1 for gs in cells(s).values()
                               if len(gs) == 3 and all(g.status == "passed" for g in gs)),
            "recovered": r["recovered"], "fired": r["fired"], "recovery_rate": r["recovery_rate"],
            "double_actions": r["double_actions"],
            "loops": sum(1 for gs in cells(s).values() for g in gs if (g.trace or {}).get("final") == "loop"),
        } for r, (_, s) in zip(rows, results)],
        "hardest_cells": [{
            "task": t, "condition": c,
            "opus": f"{sum(g.status == 'passed' for g in oc[(t, c)])}/{len(oc[(t, c)])}",
            "haiku": f"{sum(g.status == 'passed' for g in hc[(t, c)])}/{len(hc[(t, c)])}",
            "failing_checks": fails(oc[(t, c)] + hc[(t, c)])[0],
            "loops": fails(oc[(t, c)] + hc[(t, c)])[1],
        } for t, c in hardest],
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument("--budget", type=float, default=15.0)
    a = ap.parse_args()
    sys.exit(asyncio.run(main(a.out, a.budget)))
