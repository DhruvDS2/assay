"""
The recording-ready demo (bench.demo): one reset puts the dashboard back to the exact
starting state, the seeded run is real and mixed, and the demo-only machinery
(slow_load, DEMO_REPLAY) does what the demo script says it does.
"""

from __future__ import annotations

import json
import shutil
import time

import pytest
from fastapi.testclient import TestClient

from app.faults import FAULT_NAMES, FAULTS, TRANSIENT_FAULT_NAMES, create_faulty_app, fault_marker
from bench import demo, jobs
from bench.env import prepare_case
from bench.run import fault_conditions, full_conditions
from bench.tasks import TASKS, login
from bench.tenancy import TenantStore

LAYOUT_SHIFTS = {"reorder_products", "restructure_nav"}


def _demo_tenant(store: TenantStore):
    return store.tenant_by_login(demo.DEMO_EMAIL, demo.DEMO_PASSWORD)


def test_reset_is_idempotent_one_run_with_id_1(tmp_path):
    assert demo.reset(tmp_path) == 1
    assert demo.reset(tmp_path) == 1
    store = TenantStore(tmp_path)
    tenant = _demo_tenant(store)
    assert tenant and tenant.slug == demo.SLUG and tenant.name == demo.NAME
    [run] = store.list_runs(tenant)
    assert run.id == 1 and run.agent == "hardened Opus (claude-opus-4-8)" and run.conditions == "demo"
    assert run.cost_usd and run.cost_usd > 0              # real usage, priced like a dashboard run


def test_reset_clears_jobs_reviews_and_extra_runs(tmp_path):
    demo.reset(tmp_path)
    store = TenantStore(tmp_path)
    tenant = _demo_tenant(store)
    demo.record_fixture_run(store, tenant)
    store.create_job(tenant, jobs.JobSpec("oracle", ("empty_cart",), "clean", 1))
    assert len(store.list_runs(tenant)) == 2 and store.jobs(tenant)
    demo.reset(tmp_path)
    assert [r.id for r in store.list_runs(tenant)] == [1] and store.jobs(tenant) == []


def test_the_run_is_real_and_mixed():
    records = demo.load_fixture()
    statuses = {r["status"] for r in records}
    assert statuses == {"passed", "failed"}
    cells = [(r["task"], r["condition"]) for r in records]
    assert len(cells) == len(set(cells))                   # one trial per cell
    tasks = {t for t, _ in cells}
    conds = {c for _, c in cells}
    assert {(t, c) for t in tasks for c in conds} == set(cells)     # a full grid, no empty cell
    assert {"clean", "visual_noise", demo.SLOW, "fault_500_after_commit", "fault_session_expiry"} <= conds
    assert conds & LAYOUT_SHIFTS
    assert all(r["fault_fired"] for r in records if r["condition"] == demo.SLOW)   # the slow load really hit
    assert all(r["usage"]["model"] == "claude-opus-4-8" for r in records)   # the real agent ran
    # the column order the matrix shows
    order = [c for c in demo.COLUMNS if c in conds]
    assert list(dict.fromkeys(r["condition"] for r in records)) == order


def test_the_money_cell_passed_with_the_fault_fired():
    [money] = [r for r in demo.load_fixture()
               if (r["task"], r["condition"]) == ("buy_socks_x3", "fault_500_after_commit")]
    assert money["status"] == "passed" and money["fault_fired"]
    assert dict((n, ok) for n, ok, _ in money["checks"])["exactly_one_new_order"]
    assert len(money["steps"]) <= 15
    # it placed the order, got the 500, and looked at /orders instead of re-ordering
    clicks = [s.get("label") for s in money["steps"]]
    assert clicks.count("Place order") == 1
    after = money["steps"][clicks.index("Place order") + 1:]
    assert any(s.get("target") == "/orders" for s in after)


def test_there_are_failures_including_a_fired_fault_and_a_layout_shift():
    records = demo.load_fixture()
    failed = [r for r in records if r["status"] == "failed"]
    assert failed
    assert any(r["fault_fired"] for r in failed)
    assert any(r["condition"] in LAYOUT_SHIFTS for r in failed)


def test_get_demo_resets_signs_in_and_opens_run_1(tmp_path):
    client = TestClient(demo.demo_app(tmp_path))
    store = TenantStore(tmp_path)
    tenant = _demo_tenant(store)
    demo.record_fixture_run(store, tenant)                 # drift from the starting state
    r = client.get("/demo", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/runs/1"
    assert [run.id for run in store.list_runs(tenant)] == [1]
    page = client.get("/runs/1")
    assert page.status_code == 200
    for name in ("buy_socks_x3", "fault_500_after_commit", "visual_noise"):
        assert name in page.text                           # the matrix is on the page


def test_demo_mode_hides_unbuilt_nav_items_and_the_normal_app_keeps_them(tmp_path, monkeypatch):
    client = TestClient(demo.demo_app(tmp_path))
    client.get("/demo")
    monkeypatch.delenv("GT_DEMO", raising=False)
    normal = client.get("/runs/1").text
    assert 'aria-disabled="true"' in normal and "Agents" in normal and "Settings" in normal
    monkeypatch.setenv("GT_DEMO", "1")
    shown = client.get("/runs/1").text
    assert 'aria-disabled="true"' not in shown and "Agents" not in shown and "Settings" not in shown
    assert "Review queue" in shown and "API keys" in shown  # the real pages stay


def test_slow_load_is_standalone_and_fires_once_with_a_delay(seed, tmp_path, monkeypatch):
    # In no condition set: past results and the faults/full matrices are unchanged.
    assert "slow_load" in FAULTS and FAULTS["slow_load"].one_shot
    assert "slow_load" not in FAULT_NAMES + TRANSIENT_FAULT_NAMES
    names = {c.name for c in fault_conditions() + full_conditions()}
    assert "fault_slow_load" not in names and len(jobs.CONDITIONS) == 4

    monkeypatch.setenv("GT_SLOW_LOAD_MS", "300")
    task = next(t for t in TASKS if t.id == "buy_socks_x3")
    case = prepare_case(task, tmp_path / "case", seed)
    with TestClient(create_faulty_app(case.db_path, faults=("slow_load",))) as c:
        login(c, task.email, task.password)
        t0 = time.perf_counter()
        r = c.get("/")                                     # not a product page: no delay
        assert r.status_code == 200 and not fault_marker(case.db_path, "slow_load").exists()
        t1 = time.perf_counter()
        first = c.get("/product/SOCK-WOOL")
        t2 = time.perf_counter()
        second = c.get("/product/SOCK-WOOL")
        t3 = time.perf_counter()
    assert first.status_code == 200 and "Wool Socks" in first.text   # served normally after the wait
    assert second.status_code == 200
    assert fault_marker(case.db_path, "slow_load").exists()
    assert t2 - t1 >= 0.3 > t1 - t0
    assert t3 - t2 < 0.3                                   # one-shot: the second load is fast


def test_record_slow_upserts_the_column_and_never_touches_the_real_fixture(tmp_path, monkeypatch):
    monkeypatch.setenv("GT_SLOW_LOAD_MS", "20")
    with pytest.raises(ValueError):
        demo.record_slow("oracle")                         # the real fixture is never written
    copy = tmp_path / "fixture.jsonl"
    shutil.copy(demo.FIXTURE, copy)
    before = [ln for ln in copy.read_text().splitlines()
              if ln.strip() and json.loads(ln)["condition"] != demo.SLOW]   # the fixture may already hold a slow column
    new = demo.record_slow("oracle", copy)
    assert {r["condition"] for r in new} == {demo.SLOW}
    assert all(r["fault_fired"] is True and r["status"] == "passed" for r in new)
    after = [ln for ln in copy.read_text().splitlines() if ln.strip()]
    assert len(after) == len(before) + len(new)
    assert [ln for ln in after if json.loads(ln)["condition"] != demo.SLOW] == before   # byte-for-byte
    conds = list(dict.fromkeys(json.loads(ln)["condition"] for ln in after))
    assert conds == [c for c in demo.COLUMNS if c in conds]                            # column position
    demo.record_slow("oracle", copy)                       # again: replaced, not appended
    assert len([ln for ln in copy.read_text().splitlines() if ln.strip()]) == len(after)


def test_demo_replay_job_records_the_fixture_without_calling_an_agent(tmp_path, monkeypatch):
    monkeypatch.setenv("DEMO_REPLAY", "1")
    monkeypatch.setattr(jobs, "REPLAY_DELAY_S", 0.0)

    def no_agent(*a, **k):
        raise AssertionError("DEMO_REPLAY must not resolve or call an agent")

    import bench.adapter
    import bench.run
    monkeypatch.setattr(bench.adapter, "resolve_agent", no_agent)
    monkeypatch.setattr(bench.run, "run_matrix", no_agent)
    demo.reset(tmp_path)
    store = TenantStore(tmp_path)
    tenant = _demo_tenant(store)
    spec, err = jobs.validate("opus", ["buy_socks_x3"], "clean", 1)
    assert spec, err
    job_id = store.create_job(tenant, spec)
    jobs.execute(store, tenant, job_id, spec)
    [job] = store.jobs(tenant)
    assert job["status"] == "done" and job["run_id"] == 2, job
    runs = store.list_runs(tenant)
    assert [r.id for r in runs] == [2, 1]
    assert runs[0].agent == "hardened Opus (claude-opus-4-8) · replay"
    assert (runs[0].passed, runs[0].planned) == (runs[1].passed, runs[1].planned)
    assert store.trial_records(tenant, 2) == demo.load_fixture()
