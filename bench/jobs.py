"""
Runs started from the dashboard: the matrix `python -m bench eval` runs, executed by the
dashboard server off the request path and recorded straight into the tenant's runs DB
(the same record a CLI push makes). Guard rails, because a real agent spends money:
the estimate is checked against GT_RUN_BUDGET_USD (default $5) before anything runs,
and a tenant has at most one run in progress.

DEMO_REPLAY=1 (set by `python -m bench.demo serve`) skips the live agent: the job shows
as running for a moment, then records the demo fixture's real trials as a new run,
labelled `· replay`. Deterministic and $0; without the variable nothing changes.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
from dataclasses import dataclass
from typing import Optional

from bench.tasks import TASKS

# form value -> (label on the run, agent spec for bench.adapter.resolve_agent, model,
# estimated USD per trial: the 2026-12-01 measured cost, rounded up)
AGENTS: dict[str, tuple[str, str, Optional[str], float]] = {
    "oracle": ("oracle (scripted)", "oracle", None, 0.0),
    "haiku": ("hardened Haiku (claude-haiku-5-5)", "bench.a2_measure:hardened_llm_run_fn", "claude-haiku-5-5", 0.002),
    "opus": ("hardened Opus (claude-opus-4-8)", "bench.a2_measure:hardened_llm_run_fn", "claude-opus-4-8", 0.08),
}
CONDITIONS = {"clean": 1, "seven": 7, "faults": 4, "full": 10}     # name -> conditions in the set
MAX_TRIALS = 3
REPLAY_DELAY_S = 1.5     # long enough for the job card to visibly show "running"


def replaying() -> bool:
    return os.environ.get("DEMO_REPLAY", "") not in ("", "0")


def budget_usd() -> float:
    return float(os.environ.get("GT_RUN_BUDGET_USD", "5"))


@dataclass(frozen=True)
class JobSpec:
    agent: str
    tasks: tuple[str, ...]
    conditions: str
    trials: int

    @property
    def n_trials(self) -> int:
        return len(self.tasks) * CONDITIONS[self.conditions] * self.trials

    @property
    def estimate_usd(self) -> float:
        return self.n_trials * AGENTS[self.agent][3]


def validate(agent: str, tasks: list[str], conditions: str, trials: int) -> tuple[Optional[JobSpec], str]:
    """(spec, "") when the run may start, else (None, the reason to show on the form)."""
    known = [t.id for t in TASKS]
    if agent not in AGENTS:
        return None, f"Unknown agent {agent!r}."
    if not tasks:
        return None, "Pick at least one task."
    if set(tasks) - set(known):
        return None, f"Unknown task(s): {', '.join(sorted(set(tasks) - set(known)))}."
    if conditions not in CONDITIONS:
        return None, f"Unknown conditions {conditions!r}."
    if not 1 <= trials <= MAX_TRIALS:
        return None, f"Trials must be 1 to {MAX_TRIALS}."
    spec = JobSpec(agent, tuple(t for t in known if t in tasks), conditions, trials)
    if spec.estimate_usd > budget_usd():
        return None, (f"That is {spec.n_trials} trials, about ${spec.estimate_usd:.2f}: over the "
                      f"${budget_usd():.2f} budget for a dashboard run. Pick fewer tasks, conditions "
                      "or trials, or run it from the CLI.")
    return spec, ""


def execute(store, tenant, job_id: int, spec: JobSpec) -> None:
    """Run the matrix and record the run. Blocking: call it off the request path. A
    failure is recorded on the job, never raised (there's no request left to fail)."""
    from bench.adapter import resolve_agent
    from bench.compare import run_cost
    from bench.eval import _conditions
    from bench.report import render_report
    from bench.run import run_matrix
    from bench.view import run_view, trials_from_summary

    label, agent_spec, model, _ = AGENTS[spec.agent]
    store.update_job(tenant, job_id, status="running")
    if replaying():
        return _replay(store, tenant, job_id)
    try:
        run_fn = resolve_agent(agent_spec, model=model)
        tasks = tuple(t for t in TASKS if t.id in spec.tasks)
        with tempfile.TemporaryDirectory() as tmp:
            summary, _ = asyncio.run(run_matrix(tasks, _conditions(spec.conditions), spec.trials,
                                                root=tmp, run_fn=run_fn))
        records = trials_from_summary(summary)
        cost = run_cost(records)
        view = run_view(records, agent=label, cost_usd=cost)
        run_id = store.record_run(
            tenant, agent=label, conditions=spec.conditions, trials=spec.trials,
            planned=summary.planned, passed=summary.passed, trial_records=records, cost_usd=cost,
            report_html=render_report(view, title="Assay — agent eval",
                                      subtitle=f"agent={label} · conditions={spec.conditions} · "
                                               f"trials={spec.trials} · started from the dashboard"))
        store.update_job(tenant, job_id, status="done", run_id=run_id)
    except Exception as e:   # noqa: BLE001 — recorded for the person who started it
        store.update_job(tenant, job_id, status="failed", error=f"{type(e).__name__}: {e}")


def _replay(store, tenant, job_id: int) -> None:
    """DEMO_REPLAY: record the demo fixture as a new run instead of calling any agent."""
    from bench import demo

    try:
        time.sleep(REPLAY_DELAY_S)
        run_id = demo.record_fixture_run(
            store, tenant, agent=f"{demo.AGENT_LABEL} · replay",
            subtitle=f"{demo.SUBTITLE} · replayed from the fixture (DEMO_REPLAY), no agent was called")
        store.update_job(tenant, job_id, status="done", run_id=run_id)
    except Exception as e:   # noqa: BLE001 — recorded for the person who started it
        store.update_job(tenant, job_id, status="failed", error=f"{type(e).__name__}: {e}")
