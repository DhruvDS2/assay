"""
Keyless tests for C3 (bench/tenancy.py): the multi-tenant control plane.

Two things to prove: (1) the store authenticates and keeps each tenant's runs in their
OWN SQLite file so nothing leaks across tenants, and (2) the dashboard app enforces that
— session login for humans, API key for the harness, and a tenant can never read another
tenant's run even by guessing its id. Plus the dashboard renders what was pushed: the
app shell on every page, real numbers (unknown stays "—"), and the run tabs.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3

import pytest
from fastapi.testclient import TestClient

import bench.report
from bench.eval import build_run_payload
from bench.tenancy import TenantStore, create_control_app
from bench.ui import icon
from bench.view import trials_from_summary


def _store(tmp_path):
    return TenantStore(tmp_path / "control")


# --------------------------------------------------------------- store + auth

def test_create_tenant_returns_a_working_api_key(tmp_path):
    store = _store(tmp_path)
    tenant, key = store.create_tenant("acme", "Acme Inc", "ops@acme.com", "s3cret")
    assert key.startswith("ak_")
    assert store.tenant_by_api_key(key) == tenant
    assert store.tenant_by_api_key("ak_wrong") is None
    assert store.tenant_by_api_key("") is None


def test_login_checks_the_password(tmp_path):
    store = _store(tmp_path)
    tenant, _ = store.create_tenant("acme", "Acme", "ops@acme.com", "s3cret")
    assert store.tenant_by_login("ops@acme.com", "s3cret") == tenant
    assert store.tenant_by_login("ops@acme.com", "nope") is None
    assert store.tenant_by_login("ghost@acme.com", "s3cret") is None


def test_runs_are_isolated_per_tenant(tmp_path):
    store = _store(tmp_path)
    a, _ = store.create_tenant("a", "A", "a@x.com", "pw")
    b, _ = store.create_tenant("b", "B", "b@x.com", "pw")
    ra = store.record_run(a, agent="llm", conditions="seven", trials=3, planned=105, passed=73)
    rb1 = store.record_run(b, agent="oracle", conditions="clean", trials=1, planned=5, passed=5)
    rb2 = store.record_run(b, agent="oracle", conditions="seven", trials=1, planned=5, passed=4)

    assert [r.id for r in store.list_runs(a)] == [ra]
    assert [r.id for r in store.list_runs(b)] == [rb2, rb1]

    # Separate files: the same id in each tenant's DB is a DIFFERENT run (both start at 1).
    assert ra == rb1 == 1
    assert store.get_run(a, 1)[0].agent == "llm"
    assert store.get_run(b, 1)[0].agent == "oracle"
    # An id that only B has (rb2 = 2) simply doesn't exist in A's DB.
    assert store.get_run(a, rb2) is None
    assert store.trial_records(a, rb2) is None


def test_list_runs_is_newest_first(tmp_path):
    store = _store(tmp_path)
    t, _ = store.create_tenant("a", "A", "a@x.com", "pw")
    first = store.record_run(t, agent="llm", conditions="clean", trials=1, planned=5, passed=4)
    second = store.record_run(t, agent="llm", conditions="seven", trials=3, planned=105, passed=90)
    assert [r.id for r in store.list_runs(t)] == [second, first]


def test_old_runs_db_gets_the_new_columns(tmp_path):
    store = _store(tmp_path)
    tenant, _ = store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    path = store._runs_path("acme")
    path.unlink()
    old = sqlite3.connect(path)        # the runs schema as first released, with one run
    old.executescript("""
        CREATE TABLE runs (id INTEGER PRIMARY KEY, agent TEXT NOT NULL, conditions TEXT NOT NULL,
          trials INTEGER NOT NULL, planned INTEGER NOT NULL, passed INTEGER NOT NULL,
          report_html TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT (datetime('now')));
        INSERT INTO runs (agent, conditions, trials, planned, passed) VALUES ('llm', 'seven', 3, 105, 73);
    """)
    old.commit()
    old.close()

    (run,) = store.list_runs(tenant)
    assert (run.passed, run.planned, run.attempted, run.has_results) == (73, 105, None, False)
    assert run.cost_usd is None and run.gate_passed is None
    assert store.trial_records(tenant, run.id) is None
    record = {"task": "empty_cart", "condition": "clean", "trial": 0, "status": "passed", "checks": []}
    new = store.record_run(tenant, agent="llm", conditions="clean", trials=1, planned=1, passed=1,
                           trial_records=[record], cost_usd=0.1)
    latest = store.list_runs(tenant)[0]
    assert (latest.id, latest.attempted, latest.cost_usd, latest.has_results) == (new, 1, 0.1, True)


# --------------------------------------------------------------- the dashboard

def _client(store):
    return TestClient(create_control_app(store, secret_key="test-key"))


def _login(client, email="ops@acme.com", password="pw"):
    client.post("/login", data={"email": email, "password": password})
    return client


def _push(client, key, payload):
    r = client.post("/api/runs", headers={"X-API-Key": key}, json=payload)
    assert r.status_code == 201, r.text
    return r.json()["run_id"]


@pytest.fixture(scope="module")
def real_summary(tmp_path_factory):
    """One real keyless run with both outcomes: cancel_latest_order passes (with a step
    trace), empty_cart fails its cart_empty check (no steps)."""
    from bench.hardened import hardened_recovery_run_fn
    from bench.run import CLEAN, run_matrix
    from bench.tasks import CANCEL_LATEST_ORDER, EMPTY_CART

    summary, _ = asyncio.run(run_matrix((CANCEL_LATEST_ORDER, EMPTY_CART), (CLEAN,), 1,
                                        root=tmp_path_factory.mktemp("m"),
                                        run_fn=hardened_recovery_run_fn()))
    return summary


@pytest.fixture
def fake_partials(monkeypatch):
    """Stand-ins for the report's shared partials (bench.report.render_summary /
    render_timeline, owned by the report lane). The dashboard must embed exactly what
    they return, so a fake with a marker proves the wiring."""
    seen = {"views": [], "steps": []}

    def render_summary(view):
        seen["views"].append(view)
        return f'<section data-fake-summary>{view["totals"]["passed"]}/{view["totals"]["planned"]}</section>'

    def render_timeline(steps):
        seen["steps"].append(steps)
        return f'<ol data-fake-timeline="{len(steps)}"></ol>'

    monkeypatch.setattr(bench.report, "render_summary", render_summary, raising=False)
    monkeypatch.setattr(bench.report, "render_timeline", render_timeline, raising=False)
    return seen


def _disabled(label, name):
    return f'<a class="nav-item" role="link" aria-disabled="true">{icon(name)}{label}</a>'


def _assert_shell(page, slug):
    for marker in ('<div class="shell">', '<nav class="sidebar" aria-label="Main">',
                   '<header class="topbar">', '<nav class="crumbs" aria-label="Breadcrumb">',
                   '<p class="sidebar-foot">Runs on Solari sandboxes · DB-graded</p>',
                   '<link rel="stylesheet" href="/design/tokens.css">',
                   '<script src="/design/motion.js"></script>',
                   '<form method="post" action="/logout"><button class="btn" type="submit">Sign out</button></form>',
                   f'<span>Assay</span><span class="label">{slug}</span>'):
        assert marker in page, marker
    for href, name, label in (("/review", "inbox", "Review queue"), ("/keys", "key", "API keys")):
        assert f'<a class="nav-item" href="{href}"' in page and f'>{icon(name)}{label}' in page, label
    # pages that don't exist yet: disabled, and no count badge on them
    for label, name in (("Agents", "agent"), ("Settings", "gear")):
        assert _disabled(label, name) in page, label


def test_dashboard_requires_login(tmp_path):
    client = _client(_store(tmp_path))
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert client.get("/runs/1", follow_redirects=False).status_code == 303
    assert client.get("/runs/1/report", follow_redirects=False).status_code == 303


def test_design_files_are_served(tmp_path):
    client = _client(_store(tmp_path))
    css, js = client.get("/design/tokens.css"), client.get("/design/motion.js")
    assert css.status_code == 200 and css.headers["content-type"].startswith("text/css")
    assert "--heat-3-bg" in css.text
    assert js.status_code == 200 and "javascript" in js.headers["content-type"]
    assert "data-drawer-host" in js.text


def test_login_then_dashboard_lists_runs(tmp_path):
    store = _store(tmp_path)
    tenant, _ = store.create_tenant("acme", "Acme Inc", "ops@acme.com", "s3cret")
    store.record_run(tenant, agent="llm", conditions="seven", trials=3, planned=105, passed=73,
                     report_html="<html><body>REPORT-BODY</body></html>")
    client = _client(store)

    bad = client.post("/login", data={"email": "ops@acme.com", "password": "nope"},
                      follow_redirects=False)
    assert bad.status_code == 401 and "Wrong email or password" in bad.text

    ok = client.post("/login", data={"email": "ops@acme.com", "password": "s3cret"},
                     follow_redirects=False)
    assert ok.status_code == 303 and ok.headers["location"] == "/"

    page = client.get("/")   # TestClient keeps the session cookie
    assert page.status_code == 200
    # the real pass rate; attempted wasn't stored for this run, so it's unknown, not 105
    assert "Acme Inc" in page.text and "69.5%" in page.text and "—/105" in page.text


def test_login_error_renders_inline(tmp_path):
    store = _store(tmp_path)
    store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    client = _client(store)

    blank = client.get("/login").text
    assert '<label for="email">' in blank and '<label for="password">' in blank
    assert "aria-invalid" not in blank and "form-error" not in blank

    bad = client.post("/login", data={"email": "ops@acme.com", "password": "nope"})
    assert bad.status_code == 401
    page = bad.text
    assert page.count('aria-invalid="true" aria-describedby="login-error"') == 2   # both inputs
    assert f'<p class="form-error" id="login-error" role="alert">{icon("alert")}' \
           "Wrong email or password.</p>" in page
    assert 'value="ops@acme.com"' in page                       # email kept for the retry
    assert '<button class="btn btn-primary" type="submit">Sign in</button>' in page


def test_runs_list_empty_state(tmp_path):
    store = _store(tmp_path)
    store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    page = _login(_client(store)).get("/").text
    _assert_shell(page, "acme")
    assert '<div class="empty">' in page and "No runs yet" in page and "--push-url" in page
    assert "<table" not in page
    # no run with results -> Matrix has nowhere to go; no runs -> no count badge
    assert _disabled("Matrix", "grid") in page
    assert 'class="chip count' not in page


def test_runs_list_shows_real_numbers_delta_cost_and_gate(tmp_path, real_summary):
    store = _store(tmp_path)
    tenant, key = store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    store.record_run(tenant, agent="llm", conditions="clean", trials=1, planned=5, passed=4)
    store.record_run(tenant, agent="llm", conditions="clean", trials=1, planned=5, passed=5,
                     cost_usd=0.42, gate_passed=True)
    store.record_run(tenant, agent="llm", conditions="clean", trials=1, planned=5, passed=3,
                     gate_passed=False)
    client = _client(store)
    rid = _push(client, key, build_run_payload(real_summary, agent="hardened",
                                               conditions="clean", trials=1))
    page = _login(client).get("/").text
    _assert_shell(page, "acme")
    assert '<span class="chip count mono">4</span>' in page        # a real count on Runs

    rows = page.split("<tbody data-enter-rows>")[1].split("</tbody>")[0].split("</tr>")[:-1]
    assert [r.split('href="/runs/')[1].split('"')[0] for r in rows] == [str(rid), "3", "2", "1"]
    assert all(r.startswith('<tr class="is-link"><td><a ') for r in rows)   # whole-row links
    pushed, third, second, first = rows

    # the pushed run: its real pass rate and cases attempted/planned, Δ vs 60%
    rate = real_summary.passed / real_summary.planned
    assert f"{rate * 100:.1f}%" in pushed
    assert f"{real_summary.attempted}/{real_summary.planned}" in pushed
    pts = round((rate - 0.6) * 100, 1)
    assert (f'<span class="delta-up">+{pts:.1f} pts</span>' if pts > 0
            else f'<span class="delta-down">−{abs(pts):.1f} pts</span>') in pushed

    assert "60.0%" in third and '<span class="delta-down">−40.0 pts</span>' in third
    assert '<span class="chip chip-fail">gate failed</span>' in third
    assert "100.0%" in second and '<span class="delta-up">+20.0 pts</span>' in second
    assert "$0.42" in second and '<span class="chip chip-pass">gate passed</span>' in second
    # the first run has nothing to compare with, no attempted, cost or gate: all unknown
    assert "80.0%" in first and first.count("—") == 4


def test_pushed_trials_round_trip_into_the_stored_run(tmp_path, real_summary):
    payload = build_run_payload(real_summary, agent="hardened", conditions="clean", trials=1)
    # the existing keys are untouched (the Action and older dashboards read them)
    assert payload["trials"] == 1 and payload["agent"] == "hardened"
    assert (payload["planned"], payload["passed"]) == (real_summary.planned, real_summary.passed)
    assert "<" in payload["report_html"]
    assert payload["trial_records"] == trials_from_summary(real_summary)
    assert payload["cost_usd"] is None and payload["gate_passed"] is None

    store = _store(tmp_path)
    tenant, key = store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    rid = _push(_client(store), key, payload)
    assert store.trial_records(tenant, rid) == payload["trial_records"]
    run = store.list_runs(tenant)[0]
    assert run.has_results and run.attempted == real_summary.attempted
    assert run.cost_usd is None and run.gate_passed is None


def test_run_detail_has_the_shell_and_tabs_switch_content(tmp_path, real_summary, fake_partials):
    store = _store(tmp_path)
    _, key = store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    client = _client(store)
    rid = _push(client, key, build_run_payload(real_summary, agent="hardened",
                                               conditions="clean", trials=1))
    _login(client)

    def tab(name):
        r = client.get(f"/runs/{rid}" + (f"?tab={name}" if name else ""))
        assert r.status_code == 200
        _assert_shell(r.text, "acme")
        assert f'<a href="/">Runs</a>{icon("chevron")}<span aria-current="page">#{rid}</span>' in r.text
        assert '<nav class="tabs" aria-label="Run sections">' in r.text
        return r.text

    def active(page):
        return page.split('<nav class="tabs"')[1].split('aria-current="page">')[1].split("<")[0]

    summary = tab(None)
    assert active(summary) == "Summary" and "data-fake-summary" in summary
    # the latest run with results: its Summary is where Matrix points, and Matrix is current
    assert f'<a class="nav-item" href="/runs/{rid}?tab=summary" aria-current="page">' in summary
    assert f'<a class="btn" href="/runs/{rid}/report">Open report</a>' in summary
    assert active(tab("nonsense")) == "Summary"                    # unknown tab -> Summary

    cases = tab("cases")
    assert active(cases) == "Cases" and "data-fake-summary" not in cases
    body = cases.split("<tbody data-enter-rows>")[1]
    assert body.count('<tr class="is-link">') == real_summary.planned
    assert '<span class="chip chip-pass">passed</span>' in body
    assert '<span class="chip chip-fail">failed</span>' in body
    failing = body.split(">empty_cart</a>")[1].split("</tr>")[0]
    assert '<td class="mono">cart_empty</td>' in failing
    assert f'href="/runs/{rid}?tab=trace#trace-empty_cart--clean-t0"' in body

    trace = tab("trace")
    assert active(trace) == "Trace"
    with_steps = [r for r in trials_from_summary(real_summary) if r.get("steps")]
    assert len(fake_partials["steps"]) == len(with_steps) >= 1    # one timeline per traced trial
    for r in with_steps:
        assert f'<ol data-fake-timeline="{len(r["steps"])}"></ol>' in trace
    assert all(s["tone"] for steps in fake_partials["steps"] for s in steps)   # the view's steps
    assert 'id="trace-empty_cart--clean-t0"' in trace and "No steps recorded" in trace

    cost = tab("cost")
    assert active(cost) == "Cost" and "Cost not metered for this run" in cost


def test_summary_tab_embeds_render_summary(tmp_path, real_summary, fake_partials):
    store = _store(tmp_path)
    tenant, key = store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    store.record_run(tenant, agent="llm", conditions="clean", trials=1, planned=5, passed=4)
    client = _client(store)
    rid = _push(client, key, build_run_payload(real_summary, agent="hardened", conditions="clean",
                                               trials=1, cost_usd=0.42))
    fake_partials["views"].clear()       # building the payload renders the report (uses the partial too)
    page = _login(client).get(f"/runs/{rid}?tab=summary").text

    (view,) = fake_partials["views"]
    assert bench.report.render_summary(view) in page      # embedded verbatim
    assert view["agent"] == "hardened"
    assert (view["totals"]["passed"], view["totals"]["planned"]) == (real_summary.passed,
                                                                     real_summary.planned)
    assert view["baseline_pass_rate"] == 0.8               # the previous run's pass rate
    assert view["cost"]["usd"] == 0.42

    cost = client.get(f"/runs/{rid}?tab=cost").text
    assert '<span data-count="0.42" data-decimals="2">0.42</span>' in cost


def test_run_report_served_only_to_its_owner(tmp_path):
    store = _store(tmp_path)
    a, _ = store.create_tenant("a", "A", "a@x.com", "pw")
    b, _ = store.create_tenant("b", "B", "b@x.com", "pw")
    rb = store.record_run(b, agent="llm", conditions="clean", trials=1, planned=5, passed=5,
                          report_html="<html><body>B-ONLY-REPORT</body></html>")
    client = _client(store)
    client.post("/login", data={"email": "a@x.com", "password": "pw"})

    # A is logged in; B's run id must 404 for A on every path (not leak B's report).
    for path in (f"/runs/{rb}", f"/runs/{rb}?tab=cases", f"/runs/{rb}/report"):
        miss = client.get(path)
        assert miss.status_code == 404 and "B-ONLY-REPORT" not in miss.text, path
        assert "No such run" in miss.text
        _assert_shell(miss.text, "a")


def test_old_run_shows_the_shell_and_links_its_stored_report(tmp_path):
    store = _store(tmp_path)
    t, _ = store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    rid = store.record_run(t, agent="llm", conditions="seven", trials=3, planned=105, passed=73,
                           report_html="<html><body>FULL-REPORT-HERE</body></html>")
    bare = store.record_run(t, agent="llm", conditions="seven", trials=3, planned=105, passed=70)
    client = _login(_client(store))

    page = client.get(f"/runs/{rid}").text
    _assert_shell(page, "acme")
    assert "This run predates structured results" in page and "FULL-REPORT-HERE" not in page
    assert f'<a class="btn" href="/runs/{rid}/report">Open stored report</a>' in page
    assert '<nav class="tabs"' not in page

    report = client.get(f"/runs/{rid}/report")
    assert report.status_code == 200 and "FULL-REPORT-HERE" in report.text
    assert report.headers["content-security-policy"] == "sandbox allow-scripts"

    no_report = client.get(f"/runs/{bare}").text
    assert "No report was stored with it." in no_report and "/report" not in no_report
    assert client.get(f"/runs/{bare}/report").status_code == 404


def test_api_records_a_run_with_a_valid_key(tmp_path):
    store = _store(tmp_path)
    tenant, key = store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    client = _client(store)

    bad = client.post("/api/runs", headers={"X-API-Key": "ak_nope"},
                      json={"agent": "llm", "conditions": "seven", "planned": 105, "passed": 73})
    assert bad.status_code == 401

    missing = client.post("/api/runs",
                          json={"agent": "llm", "conditions": "seven", "planned": 105, "passed": 73})
    assert missing.status_code == 401

    ok = client.post("/api/runs", headers={"X-API-Key": key},
                     json={"agent": "llm", "conditions": "seven", "trials": 3,
                           "planned": 105, "passed": 73})
    assert ok.status_code == 201
    run_id = ok.json()["run_id"]
    # it landed in THIS tenant's isolated db
    assert [r.id for r in store.list_runs(tenant)] == [run_id]


def test_api_rejects_a_bad_payload(tmp_path):
    store = _store(tmp_path)
    tenant, key = store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    client = _client(store)
    base = {"agent": "llm", "conditions": "clean", "trials": 1, "planned": 1, "passed": 1}
    record = {"task": "empty_cart", "condition": "clean", "trial": 0, "status": "passed", "checks": []}
    for body in (
        {"agent": "llm"},                                              # missing planned/passed
        [base],                                                        # not an object
        {**base, "trial_records": "nope"},                             # records not a list
        {**base, "trial_records": [{"task": "empty_cart"}]},           # malformed record
        {**base, "trial_records": [{**record, "status": "failed"}]},   # disagrees with passed
        {**base, "gate_passed": "yes"},                                # not a boolean
    ):
        r = client.post("/api/runs", headers={"X-API-Key": key}, json=body)
        assert r.status_code == 400, body
    assert store.list_runs(tenant) == []


def test_eval_run_payload_lands_on_the_dashboard(tmp_path):
    """The C1->C3 loop, end to end (keyless): a real oracle eval -> build_run_payload ->
    POST /api/runs -> the run shows on the dashboard, its cases come from the pushed
    trial records, and its B1 report is still served."""
    import tempfile

    from bench.adapter import resolve_agent
    from bench.run import CLEAN, run_matrix
    from bench.tasks import TASKS

    task = next(t for t in TASKS if t.id == "empty_cart")
    with tempfile.TemporaryDirectory() as root:
        summary, _ = asyncio.run(
            run_matrix((task,), (CLEAN,), 1, root=root, run_fn=resolve_agent("oracle"))
        )
    payload = build_run_payload(summary, agent="oracle", conditions="clean", trials=1)
    assert payload["planned"] == 1 and payload["passed"] == 1 and "<" in payload["report_html"]

    store = _store(tmp_path)
    _, key = store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    client = _client(store)
    run_id = _push(client, key, payload)

    _login(client)
    listing = client.get("/").text
    assert "100.0%" in listing and "1/1" in listing                 # headline on the dashboard
    cases = client.get(f"/runs/{run_id}?tab=cases")
    assert cases.status_code == 200 and ">empty_cart</a>" in cases.text   # from the trial records
    report = client.get(f"/runs/{run_id}/report")
    assert report.status_code == 200 and "empty_cart" in report.text      # the B1 report


def test_logout_clears_the_session(tmp_path):
    store = _store(tmp_path)
    store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    client = _client(store)
    client.post("/login", data={"email": "ops@acme.com", "password": "pw"})
    assert client.get("/", follow_redirects=False).status_code == 200
    client.post("/logout")
    assert client.get("/", follow_redirects=False).status_code == 303


def test_summary_tab_renders_the_real_shared_partial(tmp_path, real_summary):
    """No stand-ins: the Summary tab is the report's own render_summary markup."""
    from bench.report import render_summary

    store = _store(tmp_path)
    tenant, key = store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    client = _client(store)
    rid = _push(client, key, build_run_payload(real_summary, agent="hardened", conditions="clean",
                                               trials=1, gate_passed=True))
    page = _login(client).get(f"/runs/{rid}?tab=summary").text
    assert 'class="sidebar"' in page and "data-drawer-host" in page
    assert page.count('class="heat heat-') == len(real_summary.cells)        # one button per cell
    assert all(f'id="panel-{c.task_id}--{c.condition}"' in page for c in real_summary.cells)
    assert render_summary.__module__ == "bench.report"


def test_browser_errors_render_the_error_page_and_api_errors_stay_json(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    store = _store(tmp_path)
    store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    client = TestClient(create_control_app(store), raise_server_exceptions=False)

    signed_out = client.get("/nope")
    assert signed_out.status_code == 404 and "Page not found" in signed_out.text
    assert 'class="sidebar"' not in signed_out.text and 'href="/login"' in signed_out.text

    client.post("/login", data={"email": "ops@acme.com", "password": "pw"})
    for path in ("/nope", "/runs/abc"):                       # unknown page, bad run id
        r = client.get(path)
        assert r.status_code == 404 and "Page not found" in r.text and 'class="sidebar"' in r.text

    assert client.get("/api/nope").json() == {"detail": "Not Found"}   # API clients keep JSON

    monkeypatch.setattr(store, "list_runs", lambda *a, **k: 1 / 0)
    boom = client.get("/")
    assert boom.status_code == 500 and "Something went wrong" in boom.text
    assert "ZeroDivisionError" not in boom.text                        # no internals leak


# --------------------------------------------------------------- API keys + review queue

def test_review_and_keys_require_login(tmp_path):
    store = _store(tmp_path)
    tenant, key = store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    client = _client(store)
    for path in ("/review", "/keys"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login", path
    form = {"run_id": 1, "task": "empty_cart", "condition": "clean", "trial": 0, "verdict": "ok"}
    for path, data in (("/keys/rotate", None), ("/review/resolve", form)):
        r = client.post(path, data=data, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login", path
    assert store.tenant_by_api_key(key) == tenant          # a signed-out rotate changed nothing


def test_rotate_key_shows_the_new_key_once_and_revokes_the_old(tmp_path):
    store = _store(tmp_path)
    tenant, old = store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    client = _login(_client(store))
    run = {"agent": "llm", "conditions": "clean", "trials": 1, "planned": 1, "passed": 1}
    _push(client, old, run)

    page = client.get("/keys")
    assert page.status_code == 200
    _assert_shell(page.text, "acme")
    assert '<a class="nav-item" href="/keys" aria-current="page">' in page.text
    for use in ("X-API-Key", "POST /api/runs", "--push-key", "ASSAY_API_KEY"):
        assert use in page.text, use
    assert '<form method="post" action="/keys/rotate">' in page.text
    assert "ak_" not in page.text                         # only a hash is stored: no key to show

    rotated = client.post("/keys/rotate")
    assert rotated.status_code == 200 and rotated.headers["cache-control"] == "no-store"
    _assert_shell(rotated.text, "acme")
    (new,) = re.findall(r"<code>(ak_[\w-]+)</code>", rotated.text)
    assert new != old and "old key stopped working" in rotated.text
    assert new not in client.get("/keys").text            # shown once

    assert client.post("/api/runs", headers={"X-API-Key": old}, json=run).status_code == 401
    _push(client, new, run)
    assert store.tenant_by_api_key(new) == tenant and store.tenant_by_api_key(old) is None
    assert len(store.list_runs(tenant)) == 2


def _rec(task, status, *, condition="clean", final="done", fault=None, checks=None):
    if checks is None:
        checks = [] if status == "skipped" else [["cart_empty", status == "passed", ""]]
    return {"task": task, "condition": condition, "trial": 0, "status": status, "checks": checks,
            "fault_fired": fault, "steps": [], "final": final}


# One trial of each kind the review queue has to tell apart.
_REVIEW_RECORDS = [
    _rec("buy_blue_shirt", "passed"),                                   # passed: not listed
    _rec("buy_socks_x3", "failed", final="max_steps"),                  # out of steps: SQL explains it
    _rec("empty_cart", "failed", final="cart is empty",                 # claimed done
         checks=[["cart_empty", False, "2 left"], ["no_new_orders", True, "0 new"]]),
    _rec("cancel_latest_order", "failed", condition="fault_error_on_checkout",
         final="max_steps", fault=True),                                # fault fired, then failed
    _rec("buy_tote_and_mug", "failed", condition="fault_error_on_checkout",
         final="bought both", fault=True),                              # both: listed once, as claimed
    _rec("set_cart_quantity", "skipped", final=""),                     # never graded
]


def _review_setup(tmp_path):
    store = _store(tmp_path)
    tenant, _ = store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    store.record_run(tenant, agent="llm", conditions="clean", trials=1, planned=5, passed=0)  # no records
    rid = store.record_run(tenant, agent="llm", conditions="clean, fault", trials=1, planned=6,
                           passed=1, trial_records=_REVIEW_RECORDS)
    return store, tenant, rid, _login(_client(store))


def test_review_queue_lists_exactly_the_three_kinds(tmp_path):
    store, tenant, rid, client = _review_setup(tmp_path)
    page = client.get("/review").text
    _assert_shell(page, "acme")
    assert '<a class="nav-item" href="/review" aria-current="page">' in page
    assert f'{icon("inbox")}Review queue<span class="chip count mono">4</span>' in page
    assert "<h2>Resolved</h2>" not in page

    rows = page.split("<tbody data-enter-rows>")[1].split("</tbody>")[0].split("</tr>")[:-1]
    expected = [("buy_tote_and_mug", "fail", "claimed done, DB disagrees"),     # worst reason first
                ("empty_cart", "fail", "claimed done, DB disagrees"),
                ("cancel_latest_order", "warn", "fault fired, then failed"),
                ("set_cart_quantity", "warn", "never graded")]
    assert len(rows) == len(expected)
    for row, (task, kind, reason) in zip(rows, expected):
        assert f">{task}</a>" in row and f'<span class="chip chip-{kind}">{reason}</span>' in row, task
        assert f'<td><a class="mono" href="/runs/{rid}">#{rid}</a></td>' in row
        assert '<form class="row" method="post" action="/review/resolve">' in row
    assert "buy_blue_shirt" not in page and "buy_socks_x3" not in page

    tote, cart, fault, skipped = rows
    assert '<td class="mono">cart_empty</td>' in cart and "cart is empty" in cart   # failing checks only
    assert f'href="/runs/{rid}?tab=trace#trace-empty_cart--clean-t0"' in cart
    assert f'href="/runs/{rid}?tab=trace#trace-cancel_latest_order--fault_error_on_checkout-t0"' in fault
    assert '<td class="mono">—</td>' in skipped and '<td class="muted">—</td>' in skipped
    # the link lands: the Trace tab carries that anchor
    assert 'id="trace-empty_cart--clean-t0"' in client.get(f"/runs/{rid}?tab=trace").text
    # every other page carries the same count
    assert f'{icon("inbox")}Review queue<span class="chip count mono">4</span>' in client.get("/").text


def test_resolving_moves_an_item_to_resolved(tmp_path):
    store, tenant, rid, client = _review_setup(tmp_path)
    form = {"run_id": rid, "task": "empty_cart", "condition": "clean", "trial": 0}
    r = client.post("/review/resolve", data={**form, "verdict": "instrument"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/review"

    page = client.get("/review").text
    waiting, resolved = page.split("<h2>Resolved</h2>")
    assert ">empty_cart</a>" not in waiting and waiting.count('action="/review/resolve"') == 3
    assert ">empty_cart</a>" in resolved and '<span class="chip">grader or instrument issue</span>' in resolved
    assert 'action="/review/resolve"' not in resolved
    assert f'{icon("inbox")}Review queue<span class="chip count mono">3</span>' in page
    assert store.reviews(tenant)[(rid, "empty_cart", "clean", 0)][0] == "instrument"

    # a verdict outside the four, or a trial that isn't in the queue: 404, nothing stored
    for bad in ({**form, "verdict": "meh"},
                {**form, "task": "buy_blue_shirt", "verdict": "ok"},     # passed
                {**form, "task": "buy_socks_x3", "verdict": "ok"}):     # ran out of steps
        assert client.post("/review/resolve", data=bad).status_code == 404, bad
    assert len(store.reviews(tenant)) == 1

    for task, condition in (("buy_tote_and_mug", "fault_error_on_checkout"),
                            ("cancel_latest_order", "fault_error_on_checkout"),
                            ("set_cart_quantity", "clean")):
        client.post("/review/resolve", data={**form, "task": task, "condition": condition,
                                             "verdict": "site_fault"})
    page = client.get("/review").text
    assert "Nothing to review" in page and "Every flagged trial has a verdict." in page
    assert page.split("<h2>Resolved</h2>")[1].split("<tbody data-enter-rows>")[1].count("<tr>") == 4
    assert 'Review queue<span class="chip count' not in page


def test_review_queue_is_per_tenant(tmp_path):
    store = _store(tmp_path)
    a, _ = store.create_tenant("a", "A", "a@x.com", "pw")
    b, _ = store.create_tenant("b", "B", "b@x.com", "pw")
    rb = store.record_run(b, agent="llm", conditions="clean", trials=1, planned=1, passed=0,
                          trial_records=[_rec("empty_cart", "failed", final="cart is empty")])
    client = _login(_client(store), "a@x.com")
    page = client.get("/review").text
    assert "empty_cart" not in page and "Nothing to review" in page and "per-trial records" in page

    # A's own run 1 exists too, but B's item isn't in A's file: resolving it is a 404
    ra = store.record_run(a, agent="llm", conditions="clean", trials=1, planned=1, passed=1,
                          trial_records=[_rec("buy_blue_shirt", "passed")])
    assert ra == rb == 1
    item = {"run_id": rb, "task": "empty_cart", "condition": "clean", "trial": 0}
    assert client.post("/review/resolve", data={**item, "verdict": "ok"}).status_code == 404
    assert store.reviews(a) == {} and store.reviews(b) == {}
    assert "empty_cart" not in client.get("/review").text

    # B sees its own item and resolves it; the verdict lands in B's file only
    client.post("/logout")
    _login(client, "b@x.com")
    assert ">empty_cart</a>" in client.get("/review").text
    client.post("/review/resolve", data={**item, "verdict": "agent_error"})
    assert list(store.reviews(b)) == [(rb, "empty_cart", "clean", 0)] and store.reviews(a) == {}


# ------------------------------------------------- new run, started from the dashboard


def _form(agent="oracle", tasks=("empty_cart",), conditions="clean", trials=1):
    return {"agent": agent, "tasks": list(tasks), "conditions": conditions, "trials": trials}


def test_new_run_needs_login(tmp_path):
    client = _client(_store(tmp_path))
    for r in (client.get("/runs/new", follow_redirects=False),
              client.post("/runs/new", data=_form(), follow_redirects=False)):
        assert r.status_code == 303 and r.headers["location"] == "/login"


def test_new_run_form_lists_agents_tasks_and_the_budget(tmp_path):
    store = _store(tmp_path)
    store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    client = _login(_client(store))
    assert 'href="/runs/new">New run</a>' in client.get("/").text        # the way in, on Runs
    page = client.get("/runs/new").text                                   # not read as run id "new"
    _assert_shell(page, "acme")
    assert page.count('type="checkbox" name="tasks"') == 10
    assert 'value="oracle"' in page and 'value="haiku"' in page and 'value="opus"' in page
    assert "$5.00" in page


def test_a_dashboard_run_executes_and_lands_on_runs(tmp_path):
    """The free oracle, one cell: the background job runs, records the run in the
    tenant's own DB, and the Runs page lists it (TestClient waits for the job)."""
    store = _store(tmp_path)
    tenant, _ = store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    client = _login(_client(store))
    r = client.post("/runs/new", data=_form(tasks=("empty_cart", "buy_blue_shirt")), follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    [run] = store.list_runs(tenant)
    assert (run.agent, run.passed, run.planned, run.conditions) == ("oracle (scripted)", 2, 2, "clean")
    [job] = store.jobs(tenant)
    assert job["status"] == "done" and job["run_id"] == run.id and job["finished_at"]
    page = client.get("/").text
    assert "oracle (scripted)" in page and "100.0%" in page
    assert 'http-equiv="refresh"' not in page                       # nothing in progress
    assert store.trial_records(tenant, run.id)[0]["checks"]          # the cases tab has trials


def test_a_run_over_budget_or_malformed_is_refused_before_anything_runs(tmp_path):
    store = _store(tmp_path)
    tenant, _ = store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    client = _login(_client(store))
    from bench.jobs import validate
    spec, _ = validate("opus", ["empty_cart", "buy_blue_shirt"], "full", 3)
    assert spec.estimate_usd == pytest.approx(4.8)                    # 60 trials x $0.08: just allowed
    for data, why in [(_form(agent="opus", tasks=("empty_cart", "buy_blue_shirt", "buy_socks_x3"),
                             conditions="full", trials=3), "over the $5.00 budget"),
                      (_form(tasks=()), "Pick at least one task"),
                      (_form(tasks=("no_such_task",)), "Unknown task"),
                      (_form(trials=4), "Trials must be 1 to 3")]:
        r = client.post("/runs/new", data=data)
        assert r.status_code == 400 and why in r.text, why
    assert store.jobs(tenant) == [] and store.list_runs(tenant) == []


def test_one_run_at_a_time_and_the_runs_page_refreshes_while_it_runs(tmp_path):
    store = _store(tmp_path)
    tenant, _ = store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    app = create_control_app(store, secret_key="test-key")
    client = _login(TestClient(app))
    from bench.jobs import JobSpec
    job_id = store.create_job(tenant, JobSpec("haiku", ("empty_cart",), "clean", 1))
    app.state.live_jobs.add(("acme", job_id))                         # as if mid-run
    page = client.get("/").text
    assert 'http-equiv="refresh" content="5"' in page and "queued" in page and "Run #1 from the dashboard" in page
    r = client.post("/runs/new", data=_form())
    assert r.status_code == 400 and "already in progress" in r.text
    app.state.live_jobs.clear()                                       # a restart: the row is stale
    page = client.get("/").text
    assert "interrupted" in page and 'http-equiv="refresh"' not in page
    assert client.post("/runs/new", data=_form(), follow_redirects=False).status_code == 303


def test_a_dashboard_run_lands_only_in_its_own_tenant(tmp_path):
    store = _store(tmp_path)
    acme, _ = store.create_tenant("acme", "Acme", "ops@acme.com", "pw")
    globex, _ = store.create_tenant("globex", "Globex", "it@globex.com", "pw2")
    _login(_client(store)).post("/runs/new", data=_form())
    assert len(store.list_runs(acme)) == 1 and store.list_runs(globex) == [] and store.jobs(globex) == []
