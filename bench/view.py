"""
The run view: the one data shape the report and the dashboard both render.

Input is the run results as they are saved: one record per trial, exactly the
JSON lines `RunSummary.trace_jsonl()` writes (task, condition, trial, status,
checks, steps, final; optional fault_fired). Output is a JSON-able dict (contract
in DESIGN.md "Run view"). Every number in it is computed from those records:
nothing is sampled or estimated here. Cost and baseline are passed in by the
caller when they are actually known, else they stay None.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Optional


def load_trials(path: str | Path) -> list[dict]:
    """Read a <report>.trace.jsonl file back into trial records."""
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def trials_from_summary(summary) -> list[dict]:
    """Trial records straight from an in-memory RunSummary."""
    return [json.loads(line) for line in summary.trace_jsonl().splitlines() if line.strip()]


def _describe(condition: str) -> str:
    if condition == "clean":
        return "the unmodified shop"
    from app.faults import FAULTS
    from app.mutations import MUTATIONS

    if condition in MUTATIONS:
        return MUTATIONS[condition].description
    fault = FAULTS.get(condition.removeprefix("fault_"))
    return fault.description if fault else ""


def _tone(step: dict, last: bool, failed: bool) -> str:
    """Timeline color: fail = the step a failed trial ended on, perturbed = a step
    the site did not behave as expected for (an action error), else ok."""
    if last and failed:
        return "fail"
    return "perturbed" if step.get("error") else "ok"


def _trial(rec: dict) -> dict:
    steps = rec.get("steps") or []
    failed = rec["status"] != "passed"
    return {
        "trial": rec["trial"],
        "status": rec["status"],                      # passed | failed | skipped
        "fault_fired": rec.get("fault_fired"),
        "checks": [{"name": n, "passed": p, "detail": d} for n, p, d in rec.get("checks", [])],
        "steps": [dict(s, tone=_tone(s, i == len(steps) - 1, failed)) for i, s in enumerate(steps)],
        "final": rec.get("final", ""),
        "replay": rec.get("replay"),                  # URL of an rrweb replay, when one was recorded
    }


def run_view(
    trials: Iterable[dict],
    *,
    agent: str,
    cost_usd: Optional[float] = None,
    baseline_pass_rate: Optional[float] = None,
) -> dict:
    trials = list(trials)
    tasks: list[str] = []
    variants: list[str] = []
    cells: dict[tuple[str, str], list[dict]] = {}
    for rec in trials:
        t, v = rec["task"], rec["condition"]
        if t not in tasks:
            tasks.append(t)
        if v not in variants:
            variants.append(v)
        cells.setdefault((t, v), []).append(rec)

    def tally(recs: list[dict]) -> dict:
        planned = len(recs)
        attempted = sum(1 for r in recs if r["status"] != "skipped")
        passed = sum(1 for r in recs if r["status"] == "passed")
        return {"passed": passed, "planned": planned, "attempted": attempted,
                "skipped": planned - attempted}

    cell_views: dict[str, dict] = {}
    rows = []
    for t in tasks:
        row_cells = []
        for v in variants:
            recs = sorted(cells.get((t, v), []), key=lambda r: r["trial"])
            cid = f"{t}--{v}"
            c = {"id": cid, "task": t, "variant": v, **tally(recs)}
            row_cells.append(c)
            cell_views[cid] = {**c, "description": _describe(v), "trials": [_trial(r) for r in recs]}
        rows.append({"task": t, "cells": row_cells,
                     **tally([r for r in trials if r["task"] == t])})
    rows.sort(key=lambda r: (r["passed"] / r["planned"] if r["planned"] else 0, r["passed"], r["task"]))

    totals = tally(trials)
    n_cells = sum(1 for k in cells)
    reliable = sum(1 for recs in cells.values()
                   if recs and all(r["status"] == "passed" for r in recs))
    pass_rate = totals["passed"] / totals["planned"] if totals["planned"] else None
    k = max((len(recs) for recs in cells.values()), default=0)
    return {
        "agent": agent,
        "tasks": [r["task"] for r in rows],           # worst first
        "variants": [{"name": v, "description": _describe(v)} for v in variants],
        "trials_per_cell": k,
        "totals": {**totals, "pass_rate": pass_rate,
                   "pass_rate_attempted": totals["passed"] / totals["attempted"] if totals["attempted"] else None,
                   "reliable_cells": reliable, "cells": n_cells},
        "baseline_pass_rate": baseline_pass_rate,
        "delta": (pass_rate - baseline_pass_rate) if pass_rate is not None and baseline_pass_rate is not None else None,
        "cost": ({"usd": cost_usd, "per_case": cost_usd / totals["attempted"] if totals["attempted"] else None}
                 if cost_usd is not None else None),
        "rows": rows,
        "variant_totals": [{"variant": v, **tally([r for r in trials if r["condition"] == v])} for v in variants],
        "cells": cell_views,
    }
