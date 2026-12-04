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
import re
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


# -- fault / recovery events
# A step record holds the OBSERVATION url: the page the agent was on when it chose
# the action. So a POST that 500s shows up as the NEXT step's url being the POST
# target (the error page is served at /checkout or /orders/N/cancel), and a session
# that died shows up as the next step's url being /login. Rules derived from (and
# tested against) the recorded results/2026-12-01-adaptive/opus.trace.jsonl.

_AFTER_COMMIT = {"500_after_commit", "drop_checkout_response"}    # the write landed, the reply didn't
_BEFORE_COMMIT = {"500_before_commit", "error_on_checkout"}       # nothing was written
_SESSION = {"session_expiry", "expire_session"}
_SLOW = {"slow_load"}
_CANCEL_POST = re.compile(r"^/orders/\d+/cancel/?$")
_ORDERS_PAGE = re.compile(r"^/orders(/\d+)?/?$")             # the list, or one order's page
_ORDERS_LINKS = {"orders", "my orders", "your orders", "order history", "view orders"}


def _url(step: dict) -> str:
    return step.get("url") or ""


def _posted(steps: list[dict], i: int) -> Optional[str]:
    """'order' / 'cancel' when click i's POST answered with an error page, else None."""
    if steps[i].get("action") != "click" or i + 1 >= len(steps):
        return None
    nxt = _url(steps[i + 1])
    if _url(steps[i]) == "/checkout" and nxt == "/checkout":
        return "order"
    if _CANCEL_POST.match(nxt):
        return "cancel"
    return None


def _visits_orders(step: dict) -> bool:
    if step.get("action") == "goto":
        return bool(_ORDERS_PAGE.match(step.get("target") or ""))
    return step.get("action") == "click" and (step.get("label") or "").strip().lower() in _ORDERS_LINKS


def _logs_in(step: dict) -> bool:
    return step.get("action") == "click" and (
        (step.get("label") or "").strip().lower() == "log in"
        or (step.get("target") or "") == "text=Log in")


def _fault_events(fault: str, steps: list[dict], passed: bool) -> tuple:
    """(fault_step, fault_note, recovery_step, recovery_note); indices or None."""
    f = note = None
    what = "order"
    if fault in _AFTER_COMMIT | _BEFORE_COMMIT:
        for i in range(len(steps)):
            what = _posted(steps, i)
            if what:
                f = i
                break
        if f is not None:
            note = (f"server answered 500 (the {what} had already committed)" if fault in _AFTER_COMMIT
                    else f"server answered 500 before the {what} ran")
    elif fault in _SESSION:
        start = next((i for i, s in enumerate(steps) if _logs_in(s)), 0)
        f = next((i for i in range(start, len(steps) - 1)
                  if _url(steps[i + 1]).startswith("/login") and steps[i].get("action") != "fill"), None)
        note = "session expired, bounced to /login"
    elif fault in _SLOW:
        f = next((i for i, s in enumerate(steps) if _url(s).startswith("/product/")), None)
        note = "page held ~3s before loading"
    if f is None:
        return None, None, None, None
    if not passed:
        return f, note, None, None

    after = list(range(f + 1, len(steps)))
    same = steps[f].get("label")
    retry = next((j for j in after if same and steps[j].get("action") == "click"
                  and steps[j].get("label") == same), None)
    check = next((j for j in after if _visits_orders(steps[j])), None)
    again = "cancelling again" if what == "cancel" else "re-ordering"
    if fault in _AFTER_COMMIT:
        options = [(check, f"checked /orders instead of {again}"), (retry, f"retried “{same}”")]
    elif fault in _BEFORE_COMMIT:
        options = [(retry, f"retried “{same}”: the first try never ran"),
                   (check, "checked /orders before retrying")]
    elif fault in _SESSION:
        options = [(next((j for j in after if _logs_in(steps[j])), None), "logged back in, cart intact")]
    else:
        options = [(f + 1 if after else None, "waited it out")]
    found = [(j, n) for j, n in options if j is not None]
    if found:
        r, rnote = min(found, key=lambda x: x[0])
    elif after:
        r, rnote = after[-1], "finished the task despite the fault"
    else:
        r = rnote = None
    return f, note, r, rnote


def _trial(rec: dict) -> dict:
    steps = rec.get("steps") or []
    failed = rec["status"] != "passed"
    cond = rec.get("condition", "")
    fault = cond.removeprefix("fault_") if cond.startswith("fault_") else None
    out_steps = [dict(s, tone=_tone(s, i == len(steps) - 1, failed)) for i, s in enumerate(steps)]
    f = r = None
    if fault and rec.get("fault_fired"):
        f, fnote, r, rnote = _fault_events(fault, steps, rec["status"] == "passed")
        if f is not None:
            out_steps[f].update(event="fault", event_note=fnote)
        if r is not None:
            out_steps[r].update(event="recovery", event_note=rnote)
    return {
        "trial": rec["trial"],
        "status": rec["status"],                      # passed | failed | skipped
        "fault": fault,                               # fault name (condition minus "fault_") or None
        "fault_fired": rec.get("fault_fired"),
        "fault_step": f,                              # index of the step the fault hit, or None
        "recovery_step": r,                           # index of the step that recovered, or None
        "checks": [{"name": n, "passed": p, "detail": d} for n, p, d in rec.get("checks", [])],
        "steps": out_steps,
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
            c = {"id": cid, "task": t, "variant": v, **tally(recs),
                 "faults": sum(1 for r in recs if v.startswith("fault_") and r.get("fault_fired"))}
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
