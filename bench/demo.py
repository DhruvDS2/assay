"""
The recording-ready demo: the dashboard on port 4100, signed in as one demo tenant
that holds exactly one finished run, plus a reset back to that exact state.

    python -m bench.demo serve         reset, then serve http://localhost:4100 (GET /demo resets + signs in)
    python -m bench.demo reset         put the store back to the starting state
    python -m bench.demo record-slow   record the fault_slow_load column into the fixture (real agent)

The run is real: `fixtures/demo_run.trace.jsonl` holds trial records copied verbatim
from the 2026-12-01 adaptive run (hardened Opus), one per cell, curated for a grid
with mixed results. `fault_slow_load` is newer than that run, so its column is
recorded separately with `record-slow`. Nothing here invents a trial.

While serving, DEMO_REPLAY=1 is set, so "New run" replays the fixture as a new run
(bench.jobs) instead of calling a live agent: deterministic, and it costs $0.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Optional

from fastapi import Request
from fastapi.responses import RedirectResponse

from bench.tenancy import Tenant, TenantStore, create_control_app

SLUG = "demo"
NAME = "Assay demo"
DEMO_EMAIL = "demo@assay.dev"
DEMO_PASSWORD = "assay-demo"
PORT = 4100
URL = f"http://localhost:{PORT}"

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "demo_run.trace.jsonl"
AGENT_LABEL = "hardened Opus (claude-opus-4-8)"
CONDITIONS_LABEL = "demo"
# Column order on the matrix (run_view orders variants by first appearance).
COLUMNS = ("clean", "visual_noise", "reorder_products", "fault_slow_load",
           "fault_500_after_commit", "fault_session_expiry")
SLOW = "fault_slow_load"
SUBTITLE = ("Real trials, curated one per cell from the 2026-12-01 adaptive run (hardened Opus, "
            "claude-opus-4-8); the fault_slow_load cells were recorded separately, since that "
            "fault is newer than the run")


def default_root() -> Path:
    return Path(os.environ.get("GT_CONTROL_ROOT", "data/demo-control"))


# ----------------------------------------------------------------- the fixture


def load_fixture(path: str | Path = FIXTURE) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def _order_key(tasks: list[str]):
    def key(rec: dict):
        cond = rec["condition"]
        col = COLUMNS.index(cond) if cond in COLUMNS else len(COLUMNS)
        return col, tasks.index(rec["task"]) if rec["task"] in tasks else len(tasks), rec["trial"]
    return key


def upsert_records(path: str | Path, new: list[dict]) -> None:
    """Replace the fixture's records for the (task, condition) cells in `new` and keep
    every other line byte-for-byte, ordered by column, then task. Atomic rename."""
    path = Path(path)
    lines = [ln for ln in path.read_text().splitlines() if ln.strip()]
    replaced = {(r["task"], r["condition"]) for r in new}
    kept = [(json.loads(ln), ln) for ln in lines]
    kept = [(r, ln) for r, ln in kept if (r["task"], r["condition"]) not in replaced]
    tasks: list[str] = []
    for r, _ in kept + [(r, None) for r in new]:
        if r["task"] not in tasks:
            tasks.append(r["task"])
    rows = kept + [(r, json.dumps(r)) for r in new]
    rows.sort(key=lambda pair: _order_key(tasks)(pair[0]))
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("\n".join(ln for _, ln in rows) + "\n")
    tmp.replace(path)


# ----------------------------------------------------------------- the store


def record_fixture_run(store: TenantStore, tenant: Tenant, *, agent: str = AGENT_LABEL,
                       subtitle: str = SUBTITLE, path: str | Path = FIXTURE) -> int:
    """Record the fixture as one run, the way bench.jobs.execute records a dashboard run."""
    from bench.compare import run_cost
    from bench.report import render_report
    from bench.view import run_view

    records = load_fixture(path)
    cost = run_cost(records)
    view = run_view(records, agent=agent, cost_usd=cost)
    totals = view["totals"]
    return store.record_run(
        tenant, agent=agent, conditions=CONDITIONS_LABEL, trials=view["trials_per_cell"],
        planned=totals["planned"], passed=totals["passed"], trial_records=records, cost_usd=cost,
        report_html=render_report(view, title="Assay — agent eval", subtitle=subtitle))


def demo_tenant(store: TenantStore) -> Tenant:
    """The demo tenant, created if missing; its name and login are reset if it exists."""
    from app.db import hash_password

    conn = store._control()
    try:
        row = conn.execute("SELECT id FROM tenants WHERE slug = ?", (SLUG,)).fetchone()
        if row:
            conn.execute("UPDATE tenants SET name = ?, email = ?, password_hash = ? WHERE id = ?",
                         (NAME, DEMO_EMAIL, hash_password(DEMO_PASSWORD), row["id"]))
            conn.commit()
    finally:
        conn.close()
    if row:
        return store.tenant_by_id(row["id"])
    tenant, _ = store.create_tenant(SLUG, NAME, DEMO_EMAIL, DEMO_PASSWORD)
    return tenant


def reset(root: str | Path | None = None) -> int:
    """Back to the starting state: the demo tenant with exactly one finished run, id 1.
    Rows are deleted, never files: the server opens a fresh connection per call, so this
    is safe while it runs. `runs.id` is a plain INTEGER PRIMARY KEY, so an empty table
    hands out id 1 again."""
    store = TenantStore(default_root() if root is None else root)
    tenant = demo_tenant(store)
    conn = store._runs(tenant.slug)
    try:
        for table in ("reviews", "jobs", "runs"):
            conn.execute(f"DELETE FROM {table}")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'sqlite_sequence'").fetchone():
            conn.execute("DELETE FROM sqlite_sequence")
        conn.commit()
    finally:
        conn.close()
    run_id = record_fixture_run(store, tenant)
    if run_id != 1:
        raise RuntimeError(f"demo reset recorded run {run_id}, expected 1")
    return run_id


# ----------------------------------------------------------------- the app


def demo_app(root: str | Path | None = None):
    """The dashboard plus GET /demo (reset + sign in + open run 1). Factory for uvicorn."""
    root = Path(default_root() if root is None else root)
    reset(root)
    store = TenantStore(root)
    app = create_control_app(store, os.environ.get("GT_SECRET_KEY", "dev-only-secret"))

    @app.get("/demo")
    def demo(request: Request):
        reset(root)
        # Forget this process's in-flight demo jobs: their rows are gone.
        app.state.live_jobs.difference_update({k for k in app.state.live_jobs if k[0] == SLUG})
        tenant = demo_tenant(store)
        request.session.clear()
        request.session["tenant_id"] = tenant.id
        return RedirectResponse("/runs/1", status_code=303)

    return app


# ----------------------------------------------------------------- record-slow


def _browsing_oracle_run_fn():
    """The scripted oracle, but it first opens a product page the way a browser would
    (the oracle itself posts straight to /cart/add), so slow_load has something to
    hit. For testing record-slow's mechanics only; never for the real fixture."""
    import re

    from fastapi.testclient import TestClient

    from bench.run import _RetrySafeClient, _compose_app
    from bench.tasks import login

    def run_fn(case, cond, trial):
        with TestClient(_compose_app(case.db_path, cond)) as client:
            login(client, case.task.email, case.task.password)
            sku = re.search(r'href="/product/([^"]+)"', client.get("/").text).group(1)
            client.get(f"/product/{sku}")
            case.task.oracle(_RetrySafeClient(client, case.task))

    return run_fn


def record_slow(agent: str = "opus", fixture: str | Path = FIXTURE) -> list[dict]:
    """Run the fixture's tasks under fault_slow_load, one trial each, and upsert the
    records into `fixture` in column position. Returns the new records."""
    import asyncio
    import tempfile

    from bench.run import Condition, run_matrix
    from bench.tasks import TASKS
    from bench.view import trials_from_summary

    fixture = Path(fixture)
    if agent == "oracle" and fixture.resolve() == FIXTURE.resolve():
        raise ValueError("refusing to write oracle records into the real fixture; pass --fixture")
    if agent == "oracle":
        run_fn = _browsing_oracle_run_fn()
    else:
        from bench.adapter import resolve_agent
        from bench.jobs import AGENTS

        if agent not in AGENTS:
            raise ValueError(f"unknown agent {agent!r}; use opus, haiku or oracle")
        _, spec, model, _ = AGENTS[agent]
        run_fn = resolve_agent(spec, model=model)

    wanted: list[str] = []
    for r in load_fixture(fixture):
        if r["task"] not in wanted:
            wanted.append(r["task"])
    tasks = tuple(t for t in TASKS if t.id in wanted)
    cond = Condition(SLOW, faults=("slow_load",))
    with tempfile.TemporaryDirectory() as tmp:
        summary, _ = asyncio.run(run_matrix(tasks, (cond,), 1, root=tmp, run_fn=run_fn))
    records = trials_from_summary(summary)
    upsert_records(fixture, records)
    return records


# ----------------------------------------------------------------- CLI


def _serve(root: Path) -> int:
    import threading
    import time

    import uvicorn

    reset(root)
    os.environ["DEMO_REPLAY"] = "1"      # "New run" replays the fixture: no agent, $0
    os.environ["GT_DEMO"] = "1"          # recording mode: the sidebar hides pages that don't exist yet
    server = uvicorn.Server(uvicorn.Config(demo_app(root), host="127.0.0.1", port=PORT,
                                           log_level="warning"))

    def announce() -> None:
        while not server.started and not server.should_exit:
            time.sleep(0.05)
        if server.started:
            print("ready", flush=True)
            print(URL, flush=True)
            print(f"login {DEMO_EMAIL} / {DEMO_PASSWORD} (or open {URL}/demo)", flush=True)

    threading.Thread(target=announce, daemon=True).start()
    server.run()
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    usage = "usage: python -m bench.demo reset | serve | record-slow [--agent opus|haiku|oracle] [--fixture PATH]"
    if not argv or argv[0] in ("-h", "--help"):
        print(usage)
        return 0 if argv else 2
    cmd, rest = argv[0], argv[1:]
    root = default_root()
    if cmd == "reset":
        run_id = reset(root)
        print(f"reset {root}: tenant {SLUG!r}, run {run_id}")
        return 0
    if cmd == "serve":
        return _serve(root)
    if cmd == "record-slow":
        def opt(name: str, default: str) -> str:
            return rest[rest.index(name) + 1] if name in rest else default

        try:
            records = record_slow(opt("--agent", "opus"), opt("--fixture", str(FIXTURE)))
        except ValueError as e:
            print(f"record-slow: {e}")
            return 2
        for r in records:
            print(f"{r['task']} x {r['condition']}: {r['status']}, fault_fired={r['fault_fired']}, "
                  f"{len(r.get('steps') or [])} steps")
        return 0
    print(usage)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
