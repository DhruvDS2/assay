"""
Compare agents in one run: the same tasks x conditions x trials, one row per agent.

`python -m bench eval --agents llm@claude-opus-4-8,hardened ...` runs each agent
through `run_matrix` from fresh databases and hands the per-agent `RunSummary`s to
`compare`. A row puts the honest numbers side by side: planned / attempted /
skipped (skipped is never folded into failed), passed, pass rate over planned and
over attempted, pass^k cells, recovery under faults (only trials where the fault
actually fired count), double actions (trials that made an extra or wrong state change:
an unwanted order, a second order, or a record they should not have touched), and
cost. Cost comes from the token usage each trial recorded. It is None when nothing
was metered, never an estimate.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Iterable, Optional

if TYPE_CHECKING:
    from bench.run import RunSummary

# USD per million (input, output) tokens. Source: Anthropic pricing as of 2026-11.
# Prompt caching (5-minute TTL): a cache write bills 1.25x the input rate, a cache read
# 0.1x; the API's input_tokens is only the uncached remainder.
CACHE_WRITE, CACHE_READ = 1.25, 0.10
# Haiku 5.5's rate is the one for prompts up to 100K tokens (an agent turn is one page).
PRICES: dict[str, tuple[float, float]] = {
    "claude-opus-4-8": (5.00, 25.00),
    "claude-haiku-5-5": (0.10, 0.50),
}

# Checks that catch an action done twice or done where it shouldn't be.
SIDE_EFFECT_CHECKS = ("no_new_orders", "exactly_one_new_order")


def is_side_effect_check(name: str) -> bool:
    return name in SIDE_EFFECT_CHECKS or name.endswith("_untouched")


def trial_cost(record: dict) -> Optional[float]:
    """USD for one trial record (a trace JSON line) from its metered usage. None when
    the trial recorded no usage or its model has no price: unknown, never a guess."""
    usage = record.get("usage")
    price = PRICES.get(usage.get("model")) if usage else None
    if price is None:
        return None
    inp = (usage["input_tokens"] + CACHE_WRITE * usage.get("cache_creation_input_tokens", 0)
           + CACHE_READ * usage.get("cache_read_input_tokens", 0))
    return (inp * price[0] + usage["output_tokens"] * price[1]) / 1_000_000


def run_cost(trials: Iterable[dict]) -> Optional[float]:
    """Total USD over trial records. None when no trial recorded usage, or when a
    metered trial can't be priced (a partial sum would understate the run)."""
    costs = [trial_cost(r) for r in trials if r.get("usage")]
    if not costs or None in costs:
        return None
    return sum(costs)


def slug(label: str) -> str:
    """A filesystem-safe name for an agent label (`a.b:fn@model` -> `a.b-fn-model`)."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip("-.") or "agent"


_N_NEW_ORDERS = re.compile(r"^(\d+) new orders? created")


def _double_action(record: dict) -> bool:
    """A failed side-effect check that means the agent did something extra or wrong.
    exactly_one_new_order also fails on 0 orders; that is doing nothing, not twice."""
    for name, ok, detail in record["checks"]:
        if ok or not is_side_effect_check(name):
            continue
        m = _N_NEW_ORDERS.match(detail or "") if name == "exactly_one_new_order" else None
        if m and int(m.group(1)) < 2:
            continue
        return True
    return False


def compare(results: list[tuple[str, RunSummary]]) -> list[dict]:
    """One row per (agent label, RunSummary), in the order given."""
    rows = []
    for agent, s in results:
        trials = [json.loads(line) for line in s.trace_jsonl().splitlines() if line.strip()]
        recovery = s.recovery()
        recovered = sum(r for r, _ in recovery.values())
        fired = sum(f for _, f in recovery.values())
        rows.append({
            "agent": agent,
            "planned": s.planned,
            "attempted": s.attempted,
            "skipped": s.skipped,
            "passed": s.passed,
            "pass_rate": s.passed_over_planned,
            "pass_rate_attempted": s.passed_over_attempted,
            "reliable_cells": len(s.reliable_cells),      # pass^k: every trial passed
            "cells": len(s.cells),
            "recovered": recovered,
            "fired": fired,
            "recovery_rate": recovered / fired if fired else None,
            "recovery": {cond: {"recovered": r, "fired": f} for cond, (r, f) in recovery.items()},
            "double_actions": sum(1 for t in trials if _double_action(t)),
            "cost_usd": run_cost(trials),
        })
    return rows


# ------------------------------------------------------------------ rendering


def _pct(x: Optional[float]) -> str:
    return "–" if x is None else f"{x:.0%}"


def _usd(x: Optional[float]) -> Optional[str]:
    return None if x is None else f"${x:.4f}" if x < 1 else f"${x:,.2f}"


def _recovery(row: dict) -> str:
    return f"{row['recovered']}/{row['fired']} {_pct(row['recovery_rate'])}" if row["fired"] else "–"


def _fault_conditions(rows: list[dict]) -> list[str]:
    return list(dict.fromkeys(c for r in rows for c in r["recovery"]))


def format_comparison(rows: list[dict]) -> str:
    """The comparison as a terminal table, plus recovery per fault."""
    w = max([5] + [len(r["agent"]) for r in rows])
    head = (f"{'agent':<{w}} {'planned':>7} {'attempted':>9} {'skipped':>7} {'passed':>6} "
            f"{'pass/plan':>9} {'pass/att':>8} {'pass^k':>7} {'recovery':>11} {'double':>6} "
            f"{'cost':>11}")
    lines = [head, "-" * len(head)]
    for r in rows:
        pass_k = f"{r['reliable_cells']}/{r['cells']}"
        lines.append(
            f"{r['agent']:<{w}} {r['planned']:>7} {r['attempted']:>9} {r['skipped']:>7} "
            f"{r['passed']:>6} {_pct(r['pass_rate']):>9} {_pct(r['pass_rate_attempted']):>8} "
            f"{pass_k:>7} {_recovery(r):>11} {r['double_actions']:>6} "
            f"{_usd(r['cost_usd']) or 'not metered':>11}"
        )
    faults = _fault_conditions(rows)
    if faults:
        lines += ["", "recovery by fault (recovered/fired):"]
        for r in rows:
            cells = "  ".join(
                f"{c} {r['recovery'][c]['recovered']}/{r['recovery'][c]['fired']}"
                if c in r["recovery"] else f"{c} –" for c in faults)
            lines.append(f"  {r['agent']:<{w}}  {cells}")
    return "\n".join(lines)


def render_comparison(rows: list[dict]) -> str:
    """The comparison as an HTML <section> for the report: DESIGN.md classes only."""
    from bench.ui import chip, esc

    def num(text: str) -> str:
        return f'<td class="num">{text}</td>'

    def tr(r: dict) -> str:
        cost = _usd(r["cost_usd"])
        return (
            f'<tr><td class="mono">{esc(r["agent"])}</td>'
            + num(f'{r["passed"]}/{r["planned"]}')
            + num(_pct(r["pass_rate"]))
            + num(f'{r["passed"]}/{r["attempted"]} · {_pct(r["pass_rate_attempted"])}')
            + num(chip("warn", f'{r["skipped"]} skipped') if r["skipped"] else "0")
            + num(f'{r["reliable_cells"]}/{r["cells"]}')
            + num(esc(_recovery(r)))
            + num(chip("fail", str(r["double_actions"])) if r["double_actions"] else chip("pass", "0"))
            + num(esc(cost) if cost else '<span class="muted">— not metered</span>')
            + "</tr>"
        )

    heads = ("Passed", "Pass rate", "Passed / attempted", "Skipped", "pass^k cells",
             "Recovery", "Double actions", "Cost")
    thead = '<th>Agent</th>' + "".join(f'<th class="num">{h}</th>' for h in heads)
    html = (
        '<section class="card" data-enter aria-labelledby="compare-title">'
        '<div class="card-head"><h2 id="compare-title">Agent comparison</h2>'
        '<span class="label">same tasks · conditions · trials</span></div>'
        '<div class="card-body matrix-scroll"><table class="table">'
        f'<thead><tr>{thead}</tr></thead>'
        f'<tbody data-enter-rows>{"".join(tr(r) for r in rows)}</tbody></table></div>'
    )
    faults = _fault_conditions(rows)
    if faults:
        def cell(r: dict, c: str) -> str:
            got = r["recovery"].get(c)
            return num(f'{got["recovered"]}/{got["fired"]}' if got and got["fired"] else "–")

        html += (
            '<div class="card-head"><h3 class="label">Recovery by fault · recovered / fired</h3></div>'
            '<div class="card-body matrix-scroll"><table class="table">'
            '<thead><tr><th>Agent</th>'
            + "".join(f'<th class="num">{esc(c)}</th>' for c in faults)
            + '</tr></thead><tbody>'
            + "".join(f'<tr><td class="mono">{esc(r["agent"])}</td>'
                      + "".join(cell(r, c) for c in faults) + "</tr>" for r in rows)
            + "</tbody></table></div>"
        )
    return html + "</section>"
