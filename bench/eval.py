"""
C1: the eval CLI + CI gate — `python -m bench eval --agent <spec> [gate flags]`.

Runs an agent across a condition set through the real engine, prints the honest
matrix summary (the same `RunSummary` the research harness uses), optionally writes
the HTML report, and returns a CI-friendly exit code: 0 when the run clears the gate,
1 when it doesn't. This is the surface a GitHub Action calls to fail a build when an
agent regresses — the eval certifying the agent, in one command.

The gate is deliberately explicit, not magic: `--min-pass-rate` thresholds
passed/planned, and infra-skips fail the build unless `--allow-skips` is set (a
skipped cell means the agent never got a fair shot — silent in a bare pass count,
loud here).

    python -m bench eval --agent oracle --conditions seven --trials 1 --min-pass-rate 1.0
    python -m bench eval --agent mypkg:make_agent --report runs/report.html --json
    python -m bench eval --agent llm --push-url http://127.0.0.1:8080 --push-key ak_...
    python -m bench eval --agents llm@claude-opus-4-8,hardened --conditions full --report runs/r.html

The last form closes the C1->C3 loop: after the run, it POSTs the summary + the B1
report to a tenant's dashboard (`bench.tenancy`) so a CI eval lands where the customer
watches it. Pushing is a side effect — a push failure is reported but never changes the
gate exit code (the gate is about the agent, not the upload).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile


def _conditions(name: str):
    from bench.run import CLEAN, fault_conditions, full_conditions, seven_conditions

    return {"clean": (CLEAN,), "seven": seven_conditions(), "faults": fault_conditions(),
            "full": full_conditions()}[name]


def _select_tasks(csv: str):
    from bench.tasks import TASKS

    if not csv:
        return TASKS
    want = {s.strip() for s in csv.split(",") if s.strip()}
    by_id = {t.id: t for t in TASKS}
    unknown = want - set(by_id)
    if unknown:
        raise SystemExit(f"unknown task id(s): {sorted(unknown)}; available: {sorted(by_id)}")
    return tuple(t for t in TASKS if t.id in want)   # preserve TASKS order


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m bench eval",
        description="Run an agent across the matrix and gate on the SQL-truth result.",
    )
    who = p.add_mutually_exclusive_group()
    who.add_argument("--agent", default="oracle",
                     help="built-in (oracle|hardened|llm) or a 'module:factory' entrypoint")
    who.add_argument("--agents", default=None,
                     help="compare agents in one run: comma-separated specs, each optionally "
                          "@<model> (e.g. llm@claude-opus-4-8,hardened)")
    p.add_argument("--model", default=None,
                   help="model id for the llm agent (or factory(model=...)); with --agents, "
                        "the default for specs without @<model>")
    p.add_argument("--conditions", choices=["clean", "seven", "faults", "full"],
                   default="seven")
    p.add_argument("--trials", type=int, default=3)
    p.add_argument("--tasks", default="", help="comma-separated task ids (default: all)")
    p.add_argument("--report", default=None, help="write the HTML report to this path")
    p.add_argument("--min-pass-rate", type=float, default=None,
                   help="fail (exit 1) if passed/planned is below this [0..1]")
    p.add_argument("--allow-skips", action="store_true",
                   help="do not fail the build on infra-skipped cells")
    p.add_argument("--json", action="store_true", help="emit a machine-readable summary")
    p.add_argument("--push-url", default=None,
                   help="dashboard base URL to POST this run to (e.g. http://127.0.0.1:8080)")
    p.add_argument("--push-key", default=None, help="tenant API key for --push-url")
    return p


def _gate(summary, *, min_pass_rate, allow_skips) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    ppp = summary.passed_over_planned
    if min_pass_rate is not None and (ppp is None or ppp < min_pass_rate):
        reasons.append(f"pass-rate {ppp if ppp is None else f'{ppp:.0%}'} < required {min_pass_rate:.0%}")
    if summary.skipped and not allow_skips:
        reasons.append(f"{summary.skipped} infra-skipped cell(s) (use --allow-skips to tolerate)")
    return (not reasons), reasons


def _summary_dict(summary, args, gate_ok, reasons) -> dict:
    return {
        "agent": args.agent,
        "conditions": args.conditions,
        "trials": args.trials,
        "planned": summary.planned,
        "attempted": summary.attempted,
        "passed": summary.passed,
        "skipped": summary.skipped,
        "passed_over_planned": summary.passed_over_planned,
        "passed_over_attempted": summary.passed_over_attempted,
        "reliable_cells": len(summary.reliable_cells),
        "total_cells": len(summary.cells),
        "gate_passed": gate_ok,
        "gate_failures": reasons,
        "cells": [
            {"task": c.task_id, "condition": c.condition, "passed": c.passed,
             "attempted": c.attempted, "planned": c.planned, "pass_hat_k": c.pass_hat_k}
            for c in summary.cells
        ],
    }


def build_run_payload(summary, *, agent: str, conditions: str, trials: int,
                      cost_usd: float | None = None, gate_passed: bool | None = None) -> dict:
    """The /api/runs body for one eval: headline numbers, the self-contained B1 report,
    and the per-trial records the dashboard renders (bench.view). `trials` stays the
    trials-per-cell count; the records go under `trial_records`. cost_usd and
    gate_passed stay None unless the caller actually knows them.
    Pure (no network) so the eval->dashboard contract is unit-testable."""
    from bench.report import render_report
    from bench.view import trials_from_summary

    return {
        "agent": agent,
        "conditions": conditions,
        "trials": trials,
        "planned": summary.planned,
        "passed": summary.passed,
        "report_html": render_report(
            summary, title="Assay — agent eval",
            subtitle=f"agent={agent} · conditions={conditions} · trials={trials}"),
        "trial_records": trials_from_summary(summary),
        "cost_usd": cost_usd,
        "gate_passed": gate_passed,
    }


def _cost(summary) -> float | None:
    """The run's real API cost from per-trial token usage (None when nothing was metered)."""
    from bench.compare import run_cost
    from bench.view import trials_from_summary

    return run_cost(trials_from_summary(summary))


def _push(summary, args, gate_ok: bool) -> tuple[bool, str]:
    import httpx

    payload = build_run_payload(summary, agent=args.agent, conditions=args.conditions,
                                trials=args.trials, cost_usd=_cost(summary), gate_passed=gate_ok)
    url = args.push_url.rstrip("/") + "/api/runs"
    try:
        r = httpx.post(url, headers={"X-API-Key": args.push_key or ""}, json=payload, timeout=30.0)
    except Exception as e:
        return False, f"push failed: {e}"
    if r.status_code == 201:
        return True, f"pushed run #{r.json().get('run_id')} to {args.push_url}"
    return False, f"push rejected: HTTP {r.status_code} {r.text[:150]}"


def main(argv: list[str] | None = None) -> int:
    from bench.adapter import resolve_agent
    from bench.run import run_matrix

    args = _build_parser().parse_args(argv)
    if args.agents:
        return _eval_agents(args)
    run_fn = resolve_agent(args.agent, model=args.model)
    tasks = _select_tasks(args.tasks)
    conditions = _conditions(args.conditions)

    with tempfile.TemporaryDirectory() as tmp:
        summary, _report = asyncio.run(
            run_matrix(tasks, conditions, args.trials, root=tmp, run_fn=run_fn)
        )

    gate_ok, reasons = _gate(summary, min_pass_rate=args.min_pass_rate, allow_skips=args.allow_skips)

    traces = None
    if args.report:
        from pathlib import Path

        from bench.report import write_report

        # Step traces first, so they survive even if rendering the report fails.
        traces = Path(args.report).with_suffix(".trace.jsonl")
        traces.write_text(summary.trace_jsonl())
        write_report(summary, args.report, agent=args.agent, cost_usd=_cost(summary),
                     title="Assay — agent eval",
                     subtitle=f"conditions={args.conditions} · trials={args.trials}")

    push_msg = None
    if args.push_url:
        if not args.push_key:
            raise SystemExit("--push-url requires --push-key")
        _, push_msg = _push(summary, args, gate_ok)

    if args.json:
        out = _summary_dict(summary, args, gate_ok, reasons)
        if push_msg is not None:
            out["push"] = push_msg
        print(json.dumps(out, indent=2))
    else:
        print(summary.format())
        print()
        print(f"agent={args.agent}  conditions={args.conditions}  trials={args.trials}")
        if args.report:
            print(f"report: {args.report}")
            print(f"traces: {traces}")
        if push_msg is not None:
            print(push_msg)
        print("GATE: PASS" if gate_ok else "GATE: FAIL — " + "; ".join(reasons))

    return 0 if gate_ok else 1


def _eval_agents(args) -> int:
    """--agents: the same matrix once per agent (each from fresh DBs), compared side by
    side. The gate applies per agent; exit 1 if any agent fails it."""
    from pathlib import Path

    from bench.adapter import resolve_agent
    from bench.compare import compare, format_comparison, slug
    from bench.run import run_matrix

    if args.push_url:
        raise SystemExit("--push-url takes a single --agent, not --agents")
    agents = []                                   # (label, spec, model)
    for item in (s.strip() for s in args.agents.split(",")):
        if item:
            spec, _, model = item.partition("@")
            agents.append((item, spec, model or args.model))
    slugs = [slug(label) for label, _, _ in agents]
    if not agents or len(set(slugs)) != len(slugs):
        raise SystemExit(f"--agents needs distinct agent specs, got {args.agents!r}")
    run_fns = [resolve_agent(spec, model=model) for _, spec, model in agents]  # fail before any run
    tasks = _select_tasks(args.tasks)
    conditions = _conditions(args.conditions)

    results = []
    for (label, _, _), run_fn in zip(agents, run_fns):
        with tempfile.TemporaryDirectory() as tmp:    # its own seed + case DBs per agent
            summary, _report = asyncio.run(
                run_matrix(tasks, conditions, args.trials, root=tmp, run_fn=run_fn))
        results.append((label, summary))

    rows = compare(results)
    for row, (_, summary) in zip(rows, results):
        row["gate_passed"], row["gate_failures"] = _gate(
            summary, min_pass_rate=args.min_pass_rate, allow_skips=args.allow_skips)

    if args.report:
        from bench.compare import render_comparison
        from bench.report import write_report

        report = Path(args.report)
        report.parent.mkdir(parents=True, exist_ok=True)
        # Per-agent results first, so they survive even if rendering the report fails.
        for s, (_, summary) in zip(slugs, results):
            report.with_name(f"{report.stem}.{s}.trace.jsonl").write_text(summary.trace_jsonl())
        report.with_name(f"{report.stem}.compare.json").write_text(json.dumps(rows, indent=2))
        first, summary = results[0]     # one report: the comparison, then the first agent's matrix
        write_report(summary, report, agent=first, cost_usd=_cost(summary),
                     prelude=render_comparison(rows), title="Assay — agent comparison",
                     subtitle=f"conditions={args.conditions} · trials={args.trials}")

    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        print(format_comparison(rows))
        print()
        print(f"agents={len(rows)}  conditions={args.conditions}  trials={args.trials}")
        if args.report:
            print(f"report: {args.report} (agent {results[0][0]})")
            print(f"results: {report.stem}.<agent>.trace.jsonl, {report.stem}.compare.json")
        for row in rows:
            print(f"GATE {row['agent']}: " + ("PASS" if row["gate_passed"]
                                              else "FAIL — " + "; ".join(row["gate_failures"])))
    return 0 if all(row["gate_passed"] for row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
