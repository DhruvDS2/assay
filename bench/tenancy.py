"""
C3 — multi-tenancy, auth, and the dashboard: the control plane that turns the eval
harness into a hosted service many customers can log into.

A tenant authenticates, owns their eval runs (strongly isolated), and views them on a
served dashboard built from the design system (DESIGN.md: design/tokens.css,
design/motion.js, bench.ui, bench.view).

Design decisions (chosen with the user, 2026-10-17):
  * **One SQLite DB per tenant** — `<root>/tenants/<slug>/runs.db`, matching the repo's
    one-db-per-case ethos. A tenant's queries only ever touch THEIR file, so a run can't
    leak across tenants by a forgotten WHERE clause — isolation is structural. A small
    control DB (`<root>/control.db`) maps tenants -> credentials.
  * **Two auth paths** — a per-tenant API key (header `X-API-Key`) for the harness/CI to
    push runs (fits C1's eval CLI / Action), and a session-cookie login for humans on the
    dashboard (reuses app/'s SessionMiddleware). API keys are high-entropy, so we store a
    plain SHA-256 for O(1) lookup; passwords use app.db's salted PBKDF2.
  * **Server-rendered** — every page is complete HTML from the server; motion.js only
    animates it (enter, count-up, the matrix drawer), so nothing depends on JS.

A pushed run carries its per-trial records (`trial_records`, the bench.view input).
The run page renders them through bench.view.run_view and the report's shared partials,
so the dashboard and the report show the same matrix. Runs pushed before records
existed keep their headline numbers and stored report.

The Review queue page lists the trials whose SQL grade is certain but doesn't explain
them (the agent claimed done and the DB disagrees, a fault fired before a failure, the
trial was never graded) and keeps one human verdict per trial in the tenant's own
runs.db (`reviews`). It is not bench/review_queue.py: that one routes *uncertain*
non-SQL grader verdicts (Wilson bands straddling a threshold) to a human.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from fastapi import BackgroundTasks, FastAPI, Form, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from app.db import connect, hash_password, verify_password
from bench import report as report_ui   # render_summary / render_timeline: read at call time
from bench import jobs as runner
from bench import ui
from bench.tasks import TASKS
from bench.view import run_view

CONTROL_SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
  id            INTEGER PRIMARY KEY,
  slug          TEXT UNIQUE NOT NULL,
  name          TEXT NOT NULL,
  email         TEXT UNIQUE NOT NULL,
  password_hash TEXT NOT NULL,
  api_key_hash  TEXT UNIQUE NOT NULL,
  created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

RUNS_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id            INTEGER PRIMARY KEY,
  agent         TEXT NOT NULL,
  conditions    TEXT NOT NULL,
  trials        INTEGER NOT NULL,
  planned       INTEGER NOT NULL,
  passed        INTEGER NOT NULL,
  report_html   TEXT NOT NULL DEFAULT '',
  created_at    TEXT NOT NULL DEFAULT (datetime('now')),
  attempted     INTEGER,
  trial_records TEXT,
  cost_usd      REAL,
  gate_passed   INTEGER
);
CREATE TABLE IF NOT EXISTS reviews (
  run_id        INTEGER NOT NULL REFERENCES runs(id),
  task          TEXT NOT NULL,
  condition     TEXT NOT NULL,
  trial         INTEGER NOT NULL,
  verdict       TEXT NOT NULL,
  resolved_at   TEXT NOT NULL DEFAULT (datetime('now')),
  PRIMARY KEY (run_id, task, condition, trial)
);
CREATE TABLE IF NOT EXISTS jobs (
  id            INTEGER PRIMARY KEY,
  agent         TEXT NOT NULL,
  tasks         TEXT NOT NULL,
  conditions    TEXT NOT NULL,
  trials        INTEGER NOT NULL,
  estimate_usd  REAL NOT NULL,
  status        TEXT NOT NULL DEFAULT 'queued',
  run_id        INTEGER,
  error         TEXT,
  created_at    TEXT NOT NULL DEFAULT (datetime('now')),
  finished_at   TEXT
);
"""

# Columns added after the first release, ALTERed onto runs DBs created before them.
# NULL means unknown (the run predates structured results), never a guess.
_ADDED_RUN_COLUMNS = {"attempted": "INTEGER", "trial_records": "TEXT",
                      "cost_usd": "REAL", "gate_passed": "INTEGER"}

_RUN_COLUMNS = ("id, agent, conditions, trials, planned, passed, created_at, attempted, "
                "cost_usd, gate_passed, trial_records IS NOT NULL AS has_results")


@dataclass(frozen=True)
class Tenant:
    id: int
    slug: str
    name: str
    email: str


@dataclass(frozen=True)
class Run:
    id: int
    agent: str
    conditions: str
    trials: int
    planned: int
    passed: int
    created_at: str
    attempted: Optional[int] = None
    cost_usd: Optional[float] = None
    gate_passed: Optional[bool] = None
    has_results: bool = False          # per-trial records were pushed with it

    @property
    def pass_rate(self) -> Optional[float]:
        return self.passed / self.planned if self.planned else None


# Why a trial needs a human look, worst first: (label, chip kind). A trial is listed
# once, under the first reason it matches (see _review_reason).
REVIEW_REASONS = (("claimed done, DB disagrees", "fail"),
                  ("fault fired, then failed", "warn"),
                  ("never graded", "warn"))
VERDICTS = {"agent_error": "agent error", "instrument": "grader or instrument issue",
            "site_fault": "site fault", "ok": "ok on review"}


@dataclass(frozen=True)
class ReviewItem:
    run: Run
    cell: dict                          # the run view's cell (task, variant, id)
    trial: dict                         # the run view's trial (status, checks, final, ...)
    reason: int                         # index into REVIEW_REASONS
    verdict: Optional[str] = None       # a VERDICTS key once a human resolved it
    resolved_at: Optional[str] = None

    @property
    def key(self) -> tuple[int, str, str, int]:
        return (self.run.id, self.cell["task"], self.cell["variant"], self.trial["trial"])


def _new_api_key() -> str:
    return "ak_" + secrets.token_urlsafe(24)


def _api_key_hash(key: str) -> str:
    # API keys are high-entropy random tokens, so a fast deterministic hash is safe and
    # lets us look a tenant up by key in one indexed query (unlike the salted password).
    return hashlib.sha256(key.encode()).hexdigest()


def _row_to_tenant(row) -> Tenant:
    return Tenant(id=row["id"], slug=row["slug"], name=row["name"], email=row["email"])


def _row_to_run(r) -> Run:
    gate = r["gate_passed"]
    return Run(r["id"], r["agent"], r["conditions"], r["trials"], r["planned"], r["passed"],
               r["created_at"], r["attempted"], r["cost_usd"],
               None if gate is None else bool(gate), bool(r["has_results"]))


class TenantStore:
    """All tenant state: the control DB + one runs DB per tenant. The only object that
    touches a tenant's file is a method given that tenant, so isolation is structural."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._control_path = self.root / "control.db"
        conn = connect(self._control_path)
        try:
            conn.executescript(CONTROL_SCHEMA)
            conn.commit()
        finally:
            conn.close()

    # -- control DB ----------------------------------------------------------

    def _control(self):
        return connect(self._control_path)

    def create_tenant(self, slug: str, name: str, email: str, password: str) -> tuple[Tenant, str]:
        """Create a tenant and return it plus its API key. The key is shown ONCE — only
        its hash is stored, so it can't be recovered later (rotate_api_key replaces it)."""
        api_key = _new_api_key()
        conn = self._control()
        try:
            cur = conn.execute(
                "INSERT INTO tenants (slug, name, email, password_hash, api_key_hash) "
                "VALUES (?, ?, ?, ?, ?)",
                (slug, name, email, hash_password(password), _api_key_hash(api_key)),
            )
            conn.commit()
            tid = cur.lastrowid
        finally:
            conn.close()
        self._runs(slug).close()   # materialize the tenant's isolated runs DB
        return Tenant(id=tid, slug=slug, name=name, email=email), api_key

    def rotate_api_key(self, tenant: Tenant) -> str:
        """Mint a new key and replace the stored hash, so the old key stops working at
        once. Returns the new key; like create_tenant's, it can only be shown now."""
        api_key = _new_api_key()
        conn = self._control()
        try:
            conn.execute("UPDATE tenants SET api_key_hash = ? WHERE id = ?",
                         (_api_key_hash(api_key), tenant.id))
            conn.commit()
        finally:
            conn.close()
        return api_key

    def tenant_by_id(self, tenant_id: int) -> Optional[Tenant]:
        conn = self._control()
        try:
            row = conn.execute("SELECT * FROM tenants WHERE id = ?", (tenant_id,)).fetchone()
        finally:
            conn.close()
        return _row_to_tenant(row) if row else None

    def tenant_by_api_key(self, key: str) -> Optional[Tenant]:
        if not key:
            return None
        conn = self._control()
        try:
            row = conn.execute(
                "SELECT * FROM tenants WHERE api_key_hash = ?", (_api_key_hash(key),)
            ).fetchone()
        finally:
            conn.close()
        return _row_to_tenant(row) if row else None

    def tenant_by_login(self, email: str, password: str) -> Optional[Tenant]:
        conn = self._control()
        try:
            row = conn.execute("SELECT * FROM tenants WHERE email = ?", (email,)).fetchone()
        finally:
            conn.close()
        if row and verify_password(password, row["password_hash"]):
            return _row_to_tenant(row)
        return None

    # -- per-tenant runs DB (isolated file) ----------------------------------

    def _runs_path(self, slug: str) -> Path:
        return self.root / "tenants" / slug / "runs.db"

    def _runs(self, slug: str):
        path = self._runs_path(slug)
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = connect(path)
        conn.executescript(RUNS_SCHEMA)
        have = {r["name"] for r in conn.execute("PRAGMA table_info(runs)")}
        for col, typ in _ADDED_RUN_COLUMNS.items():
            if col not in have:
                try:
                    conn.execute(f"ALTER TABLE runs ADD COLUMN {col} {typ}")
                except sqlite3.OperationalError:   # a concurrent request added it first
                    pass
        conn.commit()
        return conn

    def record_run(
        self,
        tenant: Tenant,
        *,
        agent: str,
        conditions: str,
        trials: int,
        planned: int,
        passed: int,
        report_html: str = "",
        trial_records: Optional[list[dict]] = None,
        cost_usd: Optional[float] = None,
        gate_passed: Optional[bool] = None,
    ) -> int:
        """Store one run. With trial_records, they must agree with passed/planned (the
        list and the run page read the same truth) and attempted is taken from them;
        malformed records raise KeyError/TypeError/ValueError."""
        attempted = None
        if trial_records is not None:
            totals = run_view(trial_records, agent=agent)["totals"]
            if (totals["passed"], totals["planned"]) != (int(passed), int(planned)):
                raise ValueError(f"trial_records say {totals['passed']}/{totals['planned']} "
                                 f"passed, payload says {passed}/{planned}")
            attempted = totals["attempted"]
        conn = self._runs(tenant.slug)
        try:
            cur = conn.execute(
                "INSERT INTO runs (agent, conditions, trials, planned, passed, report_html, "
                "attempted, trial_records, cost_usd, gate_passed) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (agent, conditions, int(trials), int(planned), int(passed), report_html,
                 attempted, None if trial_records is None else json.dumps(trial_records),
                 None if cost_usd is None else float(cost_usd),
                 None if gate_passed is None else int(gate_passed)),
            )
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()

    def list_runs(self, tenant: Tenant) -> list[Run]:
        conn = self._runs(tenant.slug)
        try:
            rows = conn.execute(
                f"SELECT {_RUN_COLUMNS} FROM runs ORDER BY id DESC"   # newest-first; id, not clock (B1 lesson)
            ).fetchall()
        finally:
            conn.close()
        return [_row_to_run(r) for r in rows]

    def get_run(self, tenant: Tenant, run_id: int) -> Optional[tuple[Run, str]]:
        """A (Run, report_html) pair, or None — looked up in THIS tenant's DB only, so a
        tenant can never fetch another's run even by guessing the id."""
        conn = self._runs(tenant.slug)
        try:
            r = conn.execute(f"SELECT {_RUN_COLUMNS}, report_html FROM runs WHERE id = ?",
                             (run_id,)).fetchone()
        finally:
            conn.close()
        return (_row_to_run(r), r["report_html"]) if r else None

    def trial_records(self, tenant: Tenant, run_id: int) -> Optional[list[dict]]:
        """The run's per-trial records (this tenant's DB only); None when the run doesn't
        exist or predates structured results."""
        conn = self._runs(tenant.slug)
        try:
            r = conn.execute("SELECT trial_records FROM runs WHERE id = ?", (run_id,)).fetchone()
        finally:
            conn.close()
        return json.loads(r["trial_records"]) if r and r["trial_records"] is not None else None

    # -- runs started from the dashboard (bench.jobs), in the tenant's own runs DB

    def create_job(self, tenant: Tenant, spec) -> int:
        conn = self._runs(tenant.slug)
        try:
            cur = conn.execute("INSERT INTO jobs (agent, tasks, conditions, trials, estimate_usd) "
                               "VALUES (?, ?, ?, ?, ?)", (spec.agent, ",".join(spec.tasks),
                                                          spec.conditions, spec.trials, spec.estimate_usd))
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()

    def update_job(self, tenant: Tenant, job_id: int, *, status: str, run_id: Optional[int] = None,
                   error: Optional[str] = None) -> None:
        done = status in ("done", "failed")
        conn = self._runs(tenant.slug)
        try:
            conn.execute("UPDATE jobs SET status = ?, run_id = ?, error = ?, finished_at = "
                         "CASE WHEN ? THEN datetime('now') END WHERE id = ?",
                         (status, run_id, error, done, job_id))
            conn.commit()
        finally:
            conn.close()

    def jobs(self, tenant: Tenant, limit: int = 5) -> list[dict]:
        """The newest dashboard-started runs, newest first."""
        conn = self._runs(tenant.slug)
        try:
            rows = conn.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        finally:
            conn.close()
        return [dict(r) for r in rows]

    def runs_with_records(self, tenant: Tenant) -> list[tuple[Run, list[dict]]]:
        """Every run in this tenant's DB that carries per-trial records, newest first."""
        conn = self._runs(tenant.slug)
        try:
            rows = conn.execute(f"SELECT {_RUN_COLUMNS}, trial_records FROM runs "
                                "WHERE trial_records IS NOT NULL ORDER BY id DESC").fetchall()
        finally:
            conn.close()
        return [(_row_to_run(r), json.loads(r["trial_records"])) for r in rows]

    def reviews(self, tenant: Tenant) -> dict[tuple[int, str, str, int], tuple[str, str]]:
        """Human verdicts in this tenant's DB: (run_id, task, condition, trial) ->
        (verdict, resolved_at)."""
        conn = self._runs(tenant.slug)
        try:
            rows = conn.execute("SELECT * FROM reviews").fetchall()
        finally:
            conn.close()
        return {(r["run_id"], r["task"], r["condition"], r["trial"]): (r["verdict"], r["resolved_at"])
                for r in rows}

    def resolve_review(self, tenant: Tenant, run_id: int, task: str, condition: str,
                       trial: int, verdict: str) -> None:
        """Record a human verdict on one trial (this tenant's DB only; resolving again
        replaces it). The caller checks the trial is in the tenant's review queue."""
        if verdict not in VERDICTS:
            raise ValueError(f"unknown verdict {verdict!r}")
        conn = self._runs(tenant.slug)
        try:
            conn.execute(
                "INSERT INTO reviews (run_id, task, condition, trial, verdict) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (run_id, task, condition, trial) "
                "DO UPDATE SET verdict = excluded.verdict, resolved_at = datetime('now')",
                (run_id, task, condition, trial, verdict))
            conn.commit()
        finally:
            conn.close()


# ----------------------------------------------------------------- HTML

esc = ui.esc
DASH = "—"   # an unknown value, never a placeholder number

# Layout the design system has no class for yet (a centered auth page, a row of
# actions, a vertical stack, a shrinkable grid column). Token values only.

# (key, label, icon). Agents and Settings have no page yet and render disabled.
_NAV = (("runs", "Runs", "runs"), ("matrix", "Matrix", "grid"), ("review", "Review queue", "inbox"),
        ("agents", "Agents", "agent"), ("keys", "API keys", "key"), ("settings", "Settings", "gear"))
_TABS = (("summary", "Summary"), ("cases", "Cases"), ("trace", "Trace"), ("cost", "Cost"))
_STATUS_CHIP = {"passed": "pass", "failed": "fail", "skipped": "warn"}


def _logo() -> str:
    return ui.icon("logo", cls="brand-mark")


def _page(title: str, body: str, head: str = "") -> str:
    return ui.document(f"{title} · Assay", body, assets="linked", extra_head=head)


def _when(created_at: str) -> str:
    """SQLite datetime('now') is UTC 'YYYY-MM-DD HH:MM:SS'."""
    iso = created_at.replace(" ", "T") + "Z"
    return f'<time datetime="{esc(iso)}">{esc(created_at[:16])}</time>'


def _pct(rate: Optional[float]) -> str:
    return DASH if rate is None else f"{rate * 100:.1f}%"


def _delta(rate: Optional[float], prev: Optional[float]) -> str:
    if rate is None or prev is None:
        return DASH
    pts = round((rate - prev) * 100, 1)
    if pts == 0:
        return '<span class="muted">0.0 pts</span>'
    cls, sign = ("delta-up", "+") if pts > 0 else ("delta-down", "−")
    return f'<span class="{cls}">{sign}{abs(pts):.1f} pts</span>'


def _usd(x: Optional[float], places: int = 2) -> str:
    return DASH if x is None else f"${x:,.{places}f}"


def _conditions(text: str) -> str:
    """A comma-joined condition list, escaped, free to wrap after each comma (one long
    unbroken token would otherwise widen the runs table and run under the drawer)."""
    return esc(text).replace(",", ",<wbr>")


def _gate_chip(gate: Optional[bool]) -> str:
    if gate is None:
        return f'<span class="muted">{DASH}</span>'
    return ui.chip("pass", "gate passed") if gate else ui.chip("fail", "gate failed")


def _empty(title: str, text: str, *, icon: str = "", action: str = "") -> str:
    mark = f'<span class="empty-icon">{ui.icon(icon)}</span>' if icon else ""
    return (f'<div class="card" data-enter><div class="empty">{mark}'
            f'<p class="empty-title">{esc(title)}</p><p class="empty-text">{text}</p>{action}</div></div>')


def _shell(tenant: Tenant, runs: list[Run], *, title: str, crumbs: list[tuple[str, str]],
           main: str, active: str = "runs", actions: str = "", pending: int = 0, head: str = "") -> str:
    """Sidebar + top bar around `main`. crumbs: (label, href); the last is the current page.
    Matrix links to the latest run with structured results; pages that don't exist yet
    are disabled. Counts are real and shown only when non-zero: Runs counts runs, Review
    queue counts the items still waiting for a verdict (`pending`). In demo mode
    (GT_DEMO=1, set by `make demo`) the disabled items are left out entirely."""
    demo_mode = os.environ.get("GT_DEMO") == "1"
    latest = next((r for r in runs if r.has_results), None)
    hrefs = {"runs": "/", "matrix": f"/runs/{latest.id}?tab=summary" if latest else None,
             "review": "/review", "keys": "/keys"}
    counts = {"runs": len(runs), "review": pending}
    items = []
    for key, label, icon in _NAV:
        inner = ui.icon(icon) + esc(label)
        if counts.get(key):
            inner += f'<span class="chip count mono">{counts[key]}</span>'
        href = hrefs.get(key)
        if href is None:
            if not demo_mode:
                items.append(f'<a class="nav-item" role="link" aria-disabled="true">{inner}</a>')
        else:
            current = ' aria-current="page"' if key == active else ""
            items.append(f'<a class="nav-item" href="{esc(href)}"{current}>{inner}</a>')

    trail = []
    for i, (label, href) in enumerate(crumbs):
        if i:
            trail.append(ui.icon("chevron"))
        trail.append(f'<a href="{esc(href)}">{esc(label)}</a>' if i < len(crumbs) - 1
                     else f'<span aria-current="page">{esc(label)}</span>')

    body = (
        '<div class="shell">'
        '<nav class="sidebar" aria-label="Main">'
        f'<a class="brand" href="/">{_logo()}<span>Assay</span><span class="label">{esc(tenant.slug)}</span></a>'
        + "".join(items) +
        '<p class="sidebar-foot">Runs on Solari sandboxes · DB-graded</p></nav>'
        '<div class="shell-content">'
        f'<header class="topbar"><nav class="crumbs" aria-label="Breadcrumb">{"".join(trail)}</nav>'
        f'<div class="row">{actions}'
        '<form method="post" action="/logout"><button class="btn" type="submit">Sign out</button></form>'
        '</div></header>'
        f'<main class="main">{main}</main></div></div>'
    )
    return _page(title, body, head)


def _heading(title: str, sub: str) -> str:
    return f'<header class="stack-md" data-enter><h1>{esc(title)}</h1><p class="muted">{sub}</p></header>'


# -- login


def _login_html(error: str = "", email: str = "") -> str:
    invalid = ' aria-invalid="true" aria-describedby="login-error"' if error else ""
    err = (f'<p class="form-error" id="login-error" role="alert">{ui.icon("alert")}{esc(error)}</p>'
           if error else "")
    body = (
        '<main class="auth">'
        '<form class="card auth-card" method="post" action="/login" data-enter>'
        '<div class="card-body stack-lg">'
        f'<span class="brand">{_logo()}<span>Assay</span></span>'
        '<div class="stack-md"><h1>Sign in</h1>'
        '<p class="muted">View your eval runs, each graded by SQL against its own database.</p></div>'
        '<div class="field"><label for="email">Email</label>'
        f'<input class="input" id="email" name="email" type="email" autocomplete="username" '
        f'required value="{esc(email)}"{invalid}></div>'
        '<div class="field"><label for="password">Password</label>'
        '<input class="input" id="password" name="password" type="password" '
        f'autocomplete="current-password" required{invalid}>{err}</div>'
        '<button class="btn btn-primary" type="submit">Sign in</button>'
        '</div></form></main>'
    )
    return _page("Sign in", body)


# -- runs list


def _job_card(jobs: list[dict], live: set) -> str:
    """The run in progress (the page refreshes itself until it lands), or the last one
    that failed or was cut off by a restart. Empty when there's nothing to say."""
    job = jobs[0] if jobs else None
    if not job or job["status"] == "done":
        return ""
    label = runner.AGENTS.get(job["agent"], (job["agent"],))[0]
    what = (f'<span class="mono">{esc(label)}</span> · {len(job["tasks"].split(","))} task(s) · '
            f'{esc(job["conditions"])} · {job["trials"]} trial(s) · est. {_usd(job["estimate_usd"])}')
    if job["id"] in live:
        chip, text = ui.chip("warn", job["status"]), "Started from the dashboard; this page refreshes until it lands."
    elif job["status"] == "failed":
        chip, text = ui.chip("fail", "failed"), esc(job["error"] or "")
    else:
        chip, text = ui.chip("neutral", "interrupted"), "The dashboard restarted while this run was in progress."
    return (f'<div class="card" data-enter><div class="card-head"><div class="row">{chip}'
            f'<span>Run #{job["id"]} from the dashboard</span></div></div>'
            f'<div class="card-body stack-md"><p>{what}</p><p class="muted">{text}</p></div></div>')


def _runs_html(tenant: Tenant, runs: list[Run], pending: int = 0, jobs: Optional[list[dict]] = None,
               live: Optional[set] = None) -> str:
    heading = _heading("Runs", f"{esc(tenant.name)} · every run graded by SQL against its own database. "
                               "Newest first; Δ compares each run with the one before it.")
    jobs, live = jobs or [], live or set()
    heading += _job_card(jobs, live)
    refresh = '<meta http-equiv="refresh" content="5">' if any(j["id"] in live for j in jobs) else ""
    new_run = '<a class="btn btn-primary" href="/runs/new">New run</a>'
    if not runs:
        table = _empty(
            "No runs yet",
            "Start one with <b>New run</b>, or push one from CI with <code>python -m bench eval "
            "--push-url &lt;this dashboard&gt; --push-key &lt;your API key&gt;</code>.",
            icon="runs")
    else:
        rows = []
        for i, r in enumerate(runs):
            prev = runs[i + 1] if i + 1 < len(runs) else None   # newest first
            skipped = r.planned - r.attempted if r.attempted is not None else 0
            status = _gate_chip(r.gate_passed)
            if skipped > 0:
                status += " " + ui.chip("warn", f"{skipped} skipped")
            rows.append(
                '<tr class="is-link">'
                f'<td><a class="mono" href="/runs/{r.id}">#{r.id}</a></td>'
                f'<td class="mono muted">{_when(r.created_at)}</td>'
                f'<td class="mono">{esc(r.agent)}</td>'
                f'<td class="muted cell-wrap">{_conditions(r.conditions)}</td>'
                f'<td class="num">{_pct(r.pass_rate)}</td>'
                f'<td class="num">{_delta(r.pass_rate, prev.pass_rate if prev else None)}</td>'
                f'<td class="num">{DASH if r.attempted is None else r.attempted}/{r.planned}</td>'
                f'<td class="num">{_usd(r.cost_usd)}</td>'
                f'<td>{status}</td></tr>'
            )
        table = (
            '<div class="card" data-enter><div class="matrix-scroll"><table class="table table-runs">'
            '<thead><tr><th>Run</th><th>Date (UTC)</th><th>Agent</th><th>Conditions</th>'
            '<th class="num">Pass rate</th><th class="num">Δ prev</th>'
            '<th class="num">Cases</th><th class="num">Cost</th><th>Status</th></tr></thead>'
            f'<tbody data-enter-rows>{"".join(rows)}</tbody></table></div></div>'
        )
    return _shell(tenant, runs, title="Runs", crumbs=[("Runs", "/")], main=heading + table,
                  pending=pending, actions=new_run, head=refresh)


# -- new run (bench.jobs)


def _new_run_html(tenant: Tenant, runs: list[Run], pending: int, *, error: str = "",
                  form: Optional[dict] = None) -> str:
    form = form or {"agent": "oracle", "tasks": [t.id for t in TASKS], "conditions": "clean", "trials": 1}
    agents = "".join(
        f'<option value="{k}"{" selected" if k == form["agent"] else ""}>{esc(label)} · '
        f'{"free" if usd == 0 else f"≈ ${usd:.3f}/trial"}</option>'
        for k, (label, _, _, usd) in runner.AGENTS.items())
    tasks = "".join(
        f'<label class="check"><input type="checkbox" name="tasks" value="{t.id}"'
        f'{" checked" if t.id in form["tasks"] else ""}><span class="mono">{t.id}</span></label>'
        for t in TASKS)
    conds = "".join(f'<option value="{k}"{" selected" if k == form["conditions"] else ""}>'
                    f'{k} · {n} condition{"s" if n > 1 else ""}</option>' for k, n in runner.CONDITIONS.items())
    err = f'<p class="form-error" role="alert">{ui.icon("alert")}{esc(error)}</p>' if error else ""
    body = (
        _heading("New run", "Run an agent across the matrix from here. Each trial gets a fresh database "
                            "and the SQL checks grade it; the run lands on Runs when it finishes.")
        + '<form class="card" method="post" action="/runs/new" data-enter><div class="card-body stack-lg">'
        f'<div class="field"><label for="agent">Agent</label><select class="input" id="agent" name="agent">{agents}</select></div>'
        f'<fieldset class="field"><legend>Tasks</legend><div class="check-grid">{tasks}</div></fieldset>'
        '<div class="row">'
        f'<div class="field"><label for="conditions">Conditions</label><select class="input" id="conditions" name="conditions">{conds}</select></div>'
        f'<div class="field"><label for="trials">Trials per cell</label><input class="input" id="trials" name="trials" '
        f'type="number" min="1" max="{runner.MAX_TRIALS}" value="{int(form["trials"])}"></div></div>'
        f'<p class="muted">Cost = tasks × conditions × trials × the agent\'s price per trial. A run estimated '
        f'over {_usd(runner.budget_usd())} is refused here (run it from the CLI instead), and one run at a time.</p>'
        f'{err}<div class="row"><button class="btn btn-primary" type="submit">Start run</button>'
        '<a class="btn" href="/">Cancel</a></div></div></form>'
    )
    return _shell(tenant, runs, title="New run", crumbs=[("Runs", "/"), ("New run", "/runs/new")],
                  main=body, pending=pending)


# -- run detail


def _trial_rows(view: dict):
    """Every trial in the view, worst task first, then variant and trial order."""
    for row in view["rows"]:
        for c in row["cells"]:
            cell = view["cells"][c["id"]]
            for t in cell["trials"]:
                yield cell, t


def _anchor(cell: dict, trial: dict) -> str:
    return f"trace-{cell['id']}-t{trial['trial']}"


def _cases_tab(run: Run, view: dict) -> str:
    rows = []
    for cell, t in _trial_rows(view):
        failing = [c["name"] for c in t["checks"] if not c["passed"]]
        rows.append(
            '<tr class="is-link">'
            f'<td><a class="mono" href="/runs/{run.id}?tab=trace#{esc(_anchor(cell, t))}">{esc(cell["task"])}</a></td>'
            f'<td class="mono muted">{esc(cell["variant"])}</td>'
            f'<td class="num">{t["trial"]}</td>'
            f'<td>{ui.chip(_STATUS_CHIP.get(t["status"], "neutral"), t["status"])}</td>'
            f'<td class="mono">{esc(", ".join(failing)) if failing else DASH}</td></tr>'
        )
    return (
        '<div class="card" data-enter>'
        f'<div class="card-head"><h2>Cases</h2><span class="muted mono">{len(rows)} trials</span></div>'
        '<div class="matrix-scroll"><table class="table"><thead><tr><th>Task</th><th>Variant</th>'
        '<th class="num">Trial</th><th>Status</th><th>Failing checks</th></tr></thead>'
        f'<tbody data-enter-rows>{"".join(rows)}</tbody></table></div></div>'
    )


def _trace_tab(view: dict) -> str:
    cards = []
    for cell, t in _trial_rows(view):
        steps = t["steps"]
        timeline = (report_ui.render_timeline(steps) if steps
                    else '<p class="muted">No steps recorded for this trial.</p>')
        final = f'<p class="step-meta">final: {esc(t["final"])}</p>' if t["final"] else ""
        cards.append(
            f'<section class="card" id="{esc(_anchor(cell, t))}" data-enter>'
            f'<div class="card-head"><h2 class="mono">{esc(cell["task"])}</h2>'
            f'<div class="row"><span class="muted mono">{esc(cell["variant"])} · trial {t["trial"]}</span>'
            f'{ui.chip(_STATUS_CHIP.get(t["status"], "neutral"), t["status"])}</div></div>'
            f'<div class="card-body stack-lg">{timeline}{final}</div></section>'
        )
    return "".join(cards) or _empty("No trials", "This run has no trial records.", icon="runs")


def _cost_tab(view: dict) -> str:
    cost = view["cost"]
    if cost is None:
        return _empty("Cost not metered for this run",
                      "The run was pushed without a cost, so there is no number to show.")
    per_case = cost["per_case"]
    return (
        '<div class="stats">'
        '<div class="card stat" data-enter><span class="label">Cost</span>'
        f'<span class="stat-value"><span data-count="{cost["usd"]}" data-decimals="2">{cost["usd"]:.2f}</span>'
        '<span class="stat-unit">USD</span></span>'
        f'<span class="stat-sub"><span class="mono">{_usd(per_case, 4)}</span> per attempted case</span></div>'
        '</div>'
    )


def _run_html(tenant: Tenant, runs: list[Run], run: Run, report_html: str,
              records: Optional[list[dict]], tab: str, pending: int = 0) -> str:
    gate = f"gate {DASH}" if run.gate_passed is None else _gate_chip(run.gate_passed)
    sub = (f'<span class="mono">{esc(run.agent)}</span> · {_conditions(run.conditions)} · '
           f'<span class="mono">{run.trials}</span> trial{"" if run.trials == 1 else "s"} per cell · '
           f'{_when(run.created_at)} UTC · '
           f'<span class="mono">{run.passed}/{run.planned}</span> passed · {gate}')
    heading = _heading(f"Run #{run.id}", sub)
    crumbs = [("Runs", "/"), (f"#{run.id}", f"/runs/{run.id}")]

    if records is None:
        link = (f'<a class="btn" href="/runs/{run.id}/report">Open stored report</a>'
                if report_html else "")
        note = ("Its stored report is still available." if report_html
                else "No report was stored with it.")
        main = heading + _empty(
            "This run predates structured results",
            f"It was pushed before runs carried per-trial records, so there is no matrix, case "
            f"list or trace to show. {note}", icon="runs", action=link)
        return _shell(tenant, runs, title=f"Run #{run.id}", crumbs=crumbs, main=main,
                      pending=pending)

    tab = tab if tab in dict(_TABS) else "summary"
    idx = next(i for i, r in enumerate(runs) if r.id == run.id)
    prev = runs[idx + 1] if idx + 1 < len(runs) else None   # newest first
    view = run_view(records, agent=run.agent, cost_usd=run.cost_usd,
                    baseline_pass_rate=prev.pass_rate if prev else None)
    current = ' aria-current="page"'
    tabs = '<nav class="tabs" aria-label="Run sections">' + "".join(
        f'<a class="tab" href="/runs/{run.id}?tab={key}"{current if key == tab else ""}>{label}</a>'
        for key, label in _TABS) + "</nav>"
    content = {
        "summary": lambda: report_ui.render_summary(view),
        "cases": lambda: _cases_tab(run, view),
        "trace": lambda: _trace_tab(view),
        "cost": lambda: _cost_tab(view),
    }[tab]()
    latest = next((r for r in runs if r.has_results), None)
    active = "matrix" if tab == "summary" and latest and latest.id == run.id else "runs"
    actions = f'<a class="btn" href="/runs/{run.id}/report">Open report</a>' if report_html else ""
    return _shell(tenant, runs, title=f"Run #{run.id}", crumbs=crumbs,
                  main=heading + tabs + content, active=active, actions=actions, pending=pending)


# -- review queue


def _review_reason(trial: dict) -> Optional[int]:
    """Index into REVIEW_REASONS, or None when the SQL grade explains the trial: it
    passed, or it failed by running out of steps (or looping) with no fault in play."""
    if trial["status"] == "failed" and trial["final"] not in ("max_steps", "loop"):
        return 0       # the agent stopped on its own, so it believed it was done
    if trial["status"] == "failed" and trial["fault_fired"]:
        return 1       # was it the fault or the agent?
    if trial["status"] == "skipped":
        return 2       # infra never let it be graded
    return None


def review_queue(results: list[tuple[Run, list[dict]]],
                 reviews: dict[tuple[int, str, str, int], tuple[str, str]]) -> list[ReviewItem]:
    """Every trial across these runs (newest first) that needs a human look, with its
    verdict if one was given. Worst reason first, then newest run, then the run view's
    order (worst task first)."""
    items = []
    for run, records in results:
        for cell, t in _trial_rows(run_view(records, agent=run.agent)):
            reason = _review_reason(t)
            if reason is not None:
                verdict, at = reviews.get((run.id, cell["task"], cell["variant"], t["trial"]),
                                          (None, None))
                items.append(ReviewItem(run, cell, t, reason, verdict, at))
    return sorted(items, key=lambda i: i.reason)    # stable: keeps the run + view order


_REVIEW_HEAD = ('<th>Run</th><th>Task</th><th>Condition</th><th class="num">Trial</th>'
                '<th>Reason</th>')


def _review_cells(item: ReviewItem) -> str:
    """The columns both review tables share: where the trial is and why it's listed.
    The task links to the trial on the run's Trace tab, as on the Cases tab."""
    run, cell, t = item.run, item.cell, item.trial
    label, kind = REVIEW_REASONS[item.reason]
    return (f'<td><a class="mono" href="/runs/{run.id}">#{run.id}</a></td>'
            f'<td><a class="mono" href="/runs/{run.id}?tab=trace#{esc(_anchor(cell, t))}">{esc(cell["task"])}</a></td>'
            f'<td class="mono muted">{esc(cell["variant"])}</td>'
            f'<td class="num">{t["trial"]}</td>'
            f'<td>{ui.chip(kind, label)}</td>')


def _resolve_form(item: ReviewItem) -> str:
    run_id, task, condition, trial = item.key
    options = "".join(f'<option value="{k}">{esc(v)}</option>' for k, v in VERDICTS.items())
    return (
        '<form class="row" method="post" action="/review/resolve">'
        f'<input type="hidden" name="run_id" value="{run_id}">'
        f'<input type="hidden" name="task" value="{esc(task)}">'
        f'<input type="hidden" name="condition" value="{esc(condition)}">'
        f'<input type="hidden" name="trial" value="{trial}">'
        f'<select class="input" name="verdict" required '
        f'aria-label="Verdict for {esc(task)} on {esc(condition)}, trial {trial}">'
        f'<option value="" selected disabled>Verdict…</option>{options}</select>'
        '<button class="btn" type="submit">Resolve</button></form>'
    )


def _review_table(title: str, items: list[ReviewItem], head: str, cells) -> str:
    n = len(items)
    rows = "".join(f"<tr>{_review_cells(i)}{cells(i)}</tr>" for i in items)
    return (
        '<div class="card" data-enter>'
        f'<div class="card-head"><h2>{esc(title)}</h2>'
        f'<span class="muted mono">{n} trial{"" if n == 1 else "s"}</span></div>'
        f'<div class="matrix-scroll"><table class="table"><thead><tr>{_REVIEW_HEAD}{head}</tr></thead>'
        f'<tbody data-enter-rows>{rows}</tbody></table></div></div>'
    )


def _review_html(tenant: Tenant, runs: list[Run], items: list[ReviewItem]) -> str:
    pending = [i for i in items if i.verdict is None]
    resolved = [i for i in items if i.verdict is not None]
    heading = _heading("Review queue", "Trials the SQL grade alone doesn't explain, worst first. "
                                       "A verdict records what a person found; the grade never changes.")

    def open_cells(i: ReviewItem) -> str:
        failing = [c["name"] for c in i.trial["checks"] if not c["passed"]]
        return (f'<td class="mono">{esc(", ".join(failing)) if failing else DASH}</td>'
                f'<td class="muted">{esc(i.trial["final"]) if i.trial["final"] else DASH}</td>'
                f'<td>{_resolve_form(i)}</td>')

    def resolved_cells(i: ReviewItem) -> str:
        return (f'<td>{ui.chip("neutral", VERDICTS.get(i.verdict, i.verdict))}</td>'
                f'<td class="mono muted">{_when(i.resolved_at)}</td>')

    if pending:
        queue = _review_table("Needs review", pending,
                              "<th>Failing checks</th><th>Final message</th><th>Verdict</th>", open_cells)
    elif not any(r.has_results for r in runs):
        queue = _empty("Nothing to review", "Runs pushed with per-trial records show up here when "
                       "a trial needs a human look.", icon="inbox")
    else:
        queue = _empty("Nothing to review", "Every flagged trial has a verdict." if resolved
                       else "No trial in your runs needs a human look.", icon="inbox")
    done = (_review_table("Resolved", resolved, "<th>Verdict</th><th>Resolved (UTC)</th>",
                          resolved_cells) if resolved else "")
    return _shell(tenant, runs, title="Review queue", crumbs=[("Review queue", "/review")],
                  main=heading + queue + done, active="review", pending=len(pending))


# -- API keys


_KEY_USES = (
    ("HTTP API", "<code>X-API-Key: &lt;key&gt;</code> header on <code>POST /api/runs</code>"),
    ("Eval CLI", "<code>python -m bench eval --push-url &lt;this dashboard&gt; --push-key &lt;key&gt;</code>"),
    ("GitHub Action", "repository secret <code>ASSAY_API_KEY</code>, passed as "
                      "<code>push-key: ${{ secrets.ASSAY_API_KEY }}</code>"),
)


def _keys_html(tenant: Tenant, runs: list[Run], pending: int = 0,
               new_key: Optional[str] = None) -> str:
    """The workspace's one API key. Only its SHA-256 is stored, so the key itself shows
    only on the response to a rotation."""
    heading = _heading("API keys", "One key per workspace. The harness and CI push runs with it; "
                                   "people sign in with email and password.")
    fresh = ""
    if new_key:
        fresh = (
            '<section class="card" data-enter>'
            '<div class="card-head"><h2>New API key</h2>'
            f'<div class="row">{ui.chip("warn", "shown once")}{ui.chip("warn", "old key revoked")}</div></div>'
            f'<div class="card-body stack-md"><p><code>{esc(new_key)}</code></p>'
            '<p class="muted" role="alert">The old key stopped working just now: anything still pushing '
            "with it gets 401. Copy this one now. Only its SHA-256 is stored, so it can't be shown again.</p>"
            '</div></section>'
        )
    uses = "".join(f"<tr><td>{label}</td><td>{how}</td></tr>" for label, how in _KEY_USES)
    key = (
        '<div class="card" data-enter>'
        f'<div class="card-head"><h2>Workspace key</h2>{ui.chip("pass", "active")}</div>'
        '<div class="card-body"><p class="muted">One key exists for this workspace. Only its SHA-256 '
        "is stored, so it can't be shown here; if it's lost, rotate it.</p></div>"
        '<div class="matrix-scroll"><table class="table"><thead><tr><th>Used by</th><th>How</th></tr></thead>'
        f'<tbody data-enter-rows>{uses}</tbody></table></div></div>'
    )
    rotate = (
        '<div class="card" data-enter><div class="card-head"><h2>Rotate key</h2></div>'
        '<div class="card-body stack-lg"><p class="muted">Mints a new key and revokes the current one '
        "at once. Pushes that still use the old key get 401 until they're updated.</p>"
        '<form method="post" action="/keys/rotate"><button class="btn" type="submit">Rotate key</button></form>'
        '</div></div>'
    )
    return _shell(tenant, runs, title="API keys", crumbs=[("API keys", "/keys")],
                  main=heading + fresh + key + rotate, active="keys", pending=pending)


def _not_found_html(tenant: Tenant, runs: list[Run], pending: int = 0) -> str:
    main = _empty("No such run", "It doesn't exist in your workspace.", icon="runs",
                  action='<a class="btn" href="/">Back to runs</a>')
    return _shell(tenant, runs, title="Not found", crumbs=[("Runs", "/"), ("Not found", "")],
                  main=main, pending=pending)


_ERRORS = {
    404: ("Page not found", "There's nothing at this address."),
    405: ("Page not found", "There's nothing at this address."),
    500: ("Something went wrong", "The dashboard hit an error rendering this page. "
                                  "Your runs are safe; try again in a moment."),
}


def _error_html(tenant: Optional[Tenant], runs: list[Run], status: int, pending: int = 0) -> str:
    """Any browser-facing error: inside the shell when signed in, a centered card when not."""
    title, text = _ERRORS.get(status, _ERRORS[500])
    if tenant:
        main = _empty(title, esc(text), icon="alert", action='<a class="btn" href="/">Back to runs</a>')
        return _shell(tenant, runs, title=title, crumbs=[("Runs", "/"), (title, "")], main=main,
                      pending=pending)
    body = (f'<main class="auth"><div class="auth-card">'
            + _empty(title, esc(text), icon="alert",
                     action='<a class="btn btn-primary" href="/login">Sign in</a>')
            + "</div></main>")
    return _page(title, body)


# -------------------------------------------------------------------- the app


def create_control_app(store: TenantStore, secret_key: str = "dev-only-secret"):
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key=secret_key)
    app.state.live_jobs = set()     # (tenant slug, job id) running in this process right now

    def current_tenant(request: Request) -> Optional[Tenant]:
        tid = request.session.get("tenant_id")
        return store.tenant_by_id(tid) if tid else None

    def queue(tenant: Tenant) -> list[ReviewItem]:
        return review_queue(store.runs_with_records(tenant), store.reviews(tenant))

    def pending(tenant: Tenant) -> int:
        """The Review queue nav count: items still waiting for a verdict."""
        return sum(1 for i in queue(tenant) if i.verdict is None)

    # Errors: browser routes get a design-system page; /api/* keeps FastAPI's JSON.
    def error_page(request: Request, status: int) -> HTMLResponse:
        try:
            tenant = current_tenant(request)
            runs = store.list_runs(tenant) if tenant else []
            waiting = pending(tenant) if tenant else 0
        except Exception:                 # the error may be the store itself: show the signed-out page
            tenant, runs, waiting = None, [], 0
        return HTMLResponse(_error_html(tenant, runs, status, waiting), status_code=status)

    @app.exception_handler(StarletteHTTPException)
    async def on_http_error(request: Request, exc: StarletteHTTPException):
        if request.url.path.startswith("/api/"):
            return await http_exception_handler(request, exc)
        return error_page(request, exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def on_bad_request(request: Request, exc: RequestValidationError):
        if request.url.path.startswith("/api/"):
            return await request_validation_exception_handler(request, exc)
        return error_page(request, 404)   # e.g. /runs/abc: there's no such page

    @app.exception_handler(Exception)
    async def on_server_error(request: Request, exc: Exception):
        return error_page(request, 500)

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.get("/design/tokens.css")
    def design_css():
        return Response(ui.design_css(), media_type="text/css")

    @app.get("/design/motion.js")
    def design_js():
        return Response(ui.design_js(), media_type="text/javascript")

    @app.get("/login", response_class=HTMLResponse)
    def login_form():
        return HTMLResponse(_login_html())

    @app.post("/login")
    def login(request: Request, email: str = Form(...), password: str = Form(...)):
        tenant = store.tenant_by_login(email, password)
        if not tenant:
            return HTMLResponse(_login_html("Wrong email or password.", email), status_code=401)
        request.session.clear()
        request.session["tenant_id"] = tenant.id
        return RedirectResponse("/", status_code=303)

    @app.post("/logout")
    def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        tenant = current_tenant(request)
        if not tenant:
            return RedirectResponse("/login", status_code=303)
        return HTMLResponse(_runs_html(tenant, store.list_runs(tenant), pending(tenant),
                                       store.jobs(tenant), live(tenant)))

    def live(tenant: Tenant) -> set:
        """This tenant's job ids running in this process (a row left 'running' by a restart isn't)."""
        return {jid for slug, jid in app.state.live_jobs if slug == tenant.slug}

    def run_job(tenant: Tenant, job_id: int, spec) -> None:
        app.state.live_jobs.add((tenant.slug, job_id))
        try:
            runner.execute(store, tenant, job_id, spec)
        finally:
            app.state.live_jobs.discard((tenant.slug, job_id))

    # Registered before /runs/{run_id}, which would otherwise read "new" as a run id.
    @app.get("/runs/new", response_class=HTMLResponse)
    def new_run_form(request: Request):
        tenant = current_tenant(request)
        if not tenant:
            return RedirectResponse("/login", status_code=303)
        return HTMLResponse(_new_run_html(tenant, store.list_runs(tenant), pending(tenant)))

    @app.post("/runs/new")
    def new_run(request: Request, background: BackgroundTasks, agent: str = Form(...),
                tasks: list[str] = Form([]), conditions: str = Form(...), trials: int = Form(...)):
        tenant = current_tenant(request)
        if not tenant:
            return RedirectResponse("/login", status_code=303)
        spec, error = runner.validate(agent, tasks, conditions, trials)
        if spec and live(tenant):
            spec, error = None, "A run is already in progress. Wait for it to land on Runs."
        if not spec:
            form = {"agent": agent, "tasks": tasks, "conditions": conditions, "trials": trials}
            return HTMLResponse(_new_run_html(tenant, store.list_runs(tenant), pending(tenant),
                                              error=error, form=form), status_code=400)
        job_id = store.create_job(tenant, spec)
        app.state.live_jobs.add((tenant.slug, job_id))   # live from now, so a double submit is refused
        background.add_task(run_job, tenant, job_id, spec)
        return RedirectResponse("/", status_code=303)

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def run_page(request: Request, run_id: int, tab: str = "summary"):
        tenant = current_tenant(request)
        if not tenant:
            return RedirectResponse("/login", status_code=303)
        runs = store.list_runs(tenant)
        got = store.get_run(tenant, run_id)   # scoped to this tenant's DB only
        if not got:
            return HTMLResponse(_not_found_html(tenant, runs, pending(tenant)), status_code=404)
        run, report = got
        return HTMLResponse(_run_html(tenant, runs, run, report,
                                      store.trial_records(tenant, run_id), tab, pending(tenant)))

    @app.get("/runs/{run_id}/report", response_class=HTMLResponse)
    def run_stored_report(request: Request, run_id: int):
        """The self-contained report pushed with the run, as stored. Sandboxed: it is
        pushed HTML, so it runs in its own origin, away from the dashboard session."""
        tenant = current_tenant(request)
        if not tenant:
            return RedirectResponse("/login", status_code=303)
        got = store.get_run(tenant, run_id)   # scoped to this tenant's DB only
        if not got or not got[1]:
            return HTMLResponse(_not_found_html(tenant, store.list_runs(tenant), pending(tenant)),
                                status_code=404)
        return HTMLResponse(got[1], headers={"Content-Security-Policy": "sandbox allow-scripts"})

    @app.get("/review", response_class=HTMLResponse)
    def review_page(request: Request):
        tenant = current_tenant(request)
        if not tenant:
            return RedirectResponse("/login", status_code=303)
        return HTMLResponse(_review_html(tenant, store.list_runs(tenant), queue(tenant)))

    @app.post("/review/resolve")
    def review_resolve(request: Request, run_id: int = Form(...), task: str = Form(...),
                       condition: str = Form(...), trial: int = Form(...), verdict: str = Form(...)):
        tenant = current_tenant(request)
        if not tenant:
            return RedirectResponse("/login", status_code=303)
        key = (run_id, task, condition, trial)
        # Only an item in THIS tenant's queue can be resolved. Another tenant's run ids
        # point into a different file, so they never match here.
        if verdict not in VERDICTS or not any(i.key == key for i in queue(tenant)):
            raise StarletteHTTPException(status_code=404)
        store.resolve_review(tenant, *key, verdict)
        return RedirectResponse("/review", status_code=303)

    @app.get("/keys", response_class=HTMLResponse)
    def keys_page(request: Request):
        tenant = current_tenant(request)
        if not tenant:
            return RedirectResponse("/login", status_code=303)
        return HTMLResponse(_keys_html(tenant, store.list_runs(tenant), pending(tenant)))

    @app.post("/keys/rotate", response_class=HTMLResponse)
    def keys_rotate(request: Request):
        """The new key is in this response and nowhere else (only its hash is stored)."""
        tenant = current_tenant(request)
        if not tenant:
            return RedirectResponse("/login", status_code=303)
        new_key = store.rotate_api_key(tenant)
        return HTMLResponse(_keys_html(tenant, store.list_runs(tenant), pending(tenant), new_key),
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/runs")
    async def api_record_run(request: Request):
        tenant = store.tenant_by_api_key(request.headers.get("x-api-key", ""))
        if not tenant:
            return JSONResponse({"error": "invalid or missing X-API-Key"}, status_code=401)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "body must be JSON"}, status_code=400)
        try:
            if not isinstance(body, dict):
                raise TypeError("body must be a JSON object")
            records = body.get("trial_records")
            if records is not None and not isinstance(records, list):
                raise TypeError("trial_records must be a list")
            cost = body.get("cost_usd")
            gate = body.get("gate_passed")
            if gate is not None and not isinstance(gate, bool):
                raise TypeError("gate_passed must be a boolean")
            run_id = store.record_run(
                tenant,
                agent=str(body["agent"]),
                conditions=str(body["conditions"]),
                trials=int(body.get("trials", 0)),
                planned=int(body["planned"]),
                passed=int(body["passed"]),
                report_html=str(body.get("report_html", "")),
                trial_records=records,
                cost_usd=None if cost is None else float(cost),
                gate_passed=gate,
            )
        except (KeyError, TypeError, ValueError) as e:
            return JSONResponse({"error": f"bad run payload: {e}"}, status_code=400)
        return JSONResponse({"run_id": run_id}, status_code=201)

    return app


def default_control_app():
    """Factory for `uvicorn bench.tenancy:default_control_app --factory`."""
    import os

    root = os.environ.get("GT_CONTROL_ROOT", "data/control")
    return create_control_app(TenantStore(root), os.environ.get("GT_SECRET_KEY", "dev-only-secret"))


# -------------------------------------------------------------------- CLI


def main(argv: Optional[list[str]] = None) -> int:
    import os
    import sys

    argv = list(sys.argv[1:] if argv is None else argv)
    root = os.environ.get("GT_CONTROL_ROOT", "data/control")
    if not argv or argv[0] in ("-h", "--help"):
        print("usage: python -m bench.tenancy <create|serve> ...")
        print("  create <slug> <name> <email> <password>   create a tenant, print its API key")
        print("  serve  [--port N]                          run the dashboard (uvicorn)")
        return 0 if argv else 2

    cmd, rest = argv[0], argv[1:]
    if cmd == "create":
        if len(rest) != 4:
            print("usage: create <slug> <name> <email> <password>")
            return 2
        store = TenantStore(root)
        tenant, api_key = store.create_tenant(*rest)
        print(f"created tenant {tenant.slug!r} (id={tenant.id})")
        print(f"API key (shown once): {api_key}")
        return 0
    if cmd == "serve":
        import uvicorn

        port = int(rest[rest.index("--port") + 1]) if "--port" in rest else 8080
        uvicorn.run(default_control_app(), host="127.0.0.1", port=port)
        return 0
    print(f"unknown command: {cmd!r}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
