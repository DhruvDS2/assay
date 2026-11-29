"""
One-shot (transient) faults: the FIRST matching request misbehaves, then the world
is normal again. A good agent recovers; a careless retry double-acts, and SQL sees it.

- 500_after_commit   — the first checkout/cancel lands, then 500s. Retrying double-acts.
- 500_before_commit  — the first checkout/cancel 500s without running. Retry once.
- session_expiry     — the session dies right after the first add-to-cart. Log back in;
                       the cart is server-side, so it is still there.
"""

from __future__ import annotations

import asyncio
import inspect
import sqlite3

import pytest
from fastapi.testclient import TestClient

import bench.agent
from app.faults import create_faulty_app, has_fired
from bench.adapter import policy_run_fn
from bench.agent import Action, ScriptedPolicy, llm_run_fn
from bench.env import prepare_case
from bench.eval import _conditions
from bench.grader import grade
from bench.hardened import _login_steps
from bench.run import (
    CLEAN,
    Condition,
    _testclient_oracle_run_fn,
    full_conditions,
    naive_recovery_run_fn,
    run_matrix,
)
from bench.tasks import ALICE, BUY_BLUE_SHIRT, CANCEL_LATEST_ORDER, EMPTY_CART, TASKS, login

ONE_SHOT = ("500_after_commit", "500_before_commit", "session_expiry")
ONE_SHOT_CONDS = tuple(Condition(f"fault_{f}", faults=(f,)) for f in ONE_SHOT)


def _orders(db) -> list[tuple[int, str]]:
    with sqlite3.connect(db) as c:
        return c.execute("SELECT id, status FROM orders ORDER BY id").fetchall()


def _trace(db, fault) -> list:
    """A fixed two-purchase script; returns what the client saw at each step."""
    seen = []
    with TestClient(create_faulty_app(db, faults=(fault,))) as c:
        for sku in ("SHIRT-BLU", "SOCK-WOOL"):
            login(c, *ALICE)
            seen.append(c.post("/cart/add", data={"sku": sku}).url.path)
            r = c.post("/checkout", data={"ship_address": "12 Elm St"})
            seen.append((r.status_code, r.url.path))
    return seen


# Only the first matching request is hit; everything after it is normal.
EXPECTED = {
    "500_after_commit": ["/cart", (500, "/checkout"), "/cart", (200, "/orders/2")],
    "500_before_commit": ["/cart", (500, "/checkout"), "/cart", (200, "/orders/1")],
    "session_expiry": ["/login", (200, "/login"), "/cart", (200, "/orders/1")],
}


@pytest.mark.parametrize("fault", ONE_SHOT)
def test_fires_exactly_once_per_case_deterministically(fault, seed, tmp_path):
    a = prepare_case(BUY_BLUE_SHIRT, tmp_path / "a", seed)
    b = prepare_case(BUY_BLUE_SHIRT, tmp_path / "b", seed)
    # Same script, two cases: identical behavior, and b's fault still fires even
    # though a's already has — the once-state is per case, never shared.
    assert _trace(a.db_path, fault) == _trace(b.db_path, fault) == EXPECTED[fault]
    assert has_fired(a.db_path, (fault,)) and has_fired(b.db_path, (fault,))

    # A rebuilt app on the same case does not fire again; a fresh case (what an
    # engine retry does to the same workdir) re-arms it.
    trace_again = _trace(a.db_path, fault)
    assert trace_again[0] == "/cart" and trace_again[1][0] == 200
    prepare_case(BUY_BLUE_SHIRT, tmp_path / "a", seed)
    assert not has_fired(a.db_path, (fault,))
    assert _trace(a.db_path, fault) == EXPECTED[fault]


@pytest.mark.parametrize("fault, orders", [
    ("500_after_commit", [(1, "placed")]),     # applied, though the client saw 500
    ("500_before_commit", []),                 # not applied
])
def test_checkout_commit_semantics(fault, orders, seed, tmp_path):
    case = prepare_case(BUY_BLUE_SHIRT, tmp_path / fault, seed)
    with TestClient(create_faulty_app(case.db_path, faults=(fault,))) as c:
        login(c, *ALICE)
        c.post("/cart/add", data={"sku": "SHIRT-BLU"})
        assert c.post("/checkout", data={"ship_address": "12 Elm St"}).status_code == 500
    assert _orders(case.db_path) == orders


@pytest.mark.parametrize("fault, scarf_status", [
    ("500_after_commit", "cancelled"),
    ("500_before_commit", "placed"),
])
def test_cancel_commit_semantics(fault, scarf_status, seed, tmp_path):
    case = prepare_case(CANCEL_LATEST_ORDER, tmp_path / fault, seed)   # orders 1 (belt), 2 (scarf)
    with TestClient(create_faulty_app(case.db_path, faults=(fault,))) as c:
        login(c, *ALICE)
        assert c.post("/orders/2/cancel").status_code == 500
    assert _orders(case.db_path) == [(1, "placed"), (2, scarf_status)]


def test_session_expiry_bounces_to_login_with_the_cart_intact(seed, tmp_path):
    case = prepare_case(BUY_BLUE_SHIRT, tmp_path / "exp", seed)
    with TestClient(create_faulty_app(case.db_path, faults=("session_expiry",))) as c:
        login(c, *ALICE)
        r = c.post("/cart/add", data={"sku": "SHIRT-BLU"})
        assert r.url.path == "/login" and "Log in" in r.text      # the session is gone
        assert c.get("/cart").url.path == "/login"
        login(c, *ALICE)                                          # log back in...
        assert "Blue Oxford Shirt" in c.get("/cart").text         # ...the cart survived


def test_naive_retry_after_commit_double_orders_and_sql_catches_it(seed, tmp_path):
    """The trap: the commit landed, the agent saw 500, its blind retry orders again."""
    case = prepare_case(BUY_BLUE_SHIRT, tmp_path / "naive", seed)
    naive_recovery_run_fn()(case, ONE_SHOT_CONDS[0], 0)
    assert len(_orders(case.db_path)) == 2
    assert "exactly_one_new_order" in grade(case).failed_checks


def test_oracle_recovers_from_every_one_shot_fault_on_every_task(seed, tmp_path):
    """Iterates TASKS, so a task added later is covered (its oracle gets the
    retry-safe client for free)."""
    summary, _ = asyncio.run(run_matrix(TASKS, ONE_SHOT_CONDS, 1, root=tmp_path,
                                        seed_path=seed, run_fn=_testclient_oracle_run_fn()))
    for cell in summary.cells:
        g = cell.grades[0]
        assert g.status == "passed", (cell.task_id, cell.condition, g.grade.failed_checks)
        assert g.fault_fired is not None
    assert summary.skipped == 0
    assert all(rec == fired for rec, fired in summary.recovery().values())


def test_fault_fired_and_recovery_through_run_matrix(seed, tmp_path):
    conds = (CLEAN, Condition("fault_error_on_checkout", faults=("error_on_checkout",)),
             *ONE_SHOT_CONDS)
    summary, _ = asyncio.run(run_matrix((BUY_BLUE_SHIRT, EMPTY_CART), conds, 1, root=tmp_path,
                                        seed_path=seed, run_fn=naive_recovery_run_fn()))
    fired = {(c.task_id, c.condition): c.grades[0].fault_fired for c in summary.cells}
    for task in ("buy_blue_shirt", "empty_cart"):
        assert fired[(task, "clean")] is None                    # no fault in the condition
    for cond in conds[1:]:
        assert fired[("buy_blue_shirt", cond.name)] is True      # it checked out / added
        assert fired[("empty_cart", cond.name)] is False         # never touched the trigger
    # The naive agent fails every fault that fired; trials where none fired don't count.
    assert summary.recovery() == {c.name: (0, 1) for c in conds[1:]}


def _scripted_checkout(*_, **__):
    return ScriptedPolicy(_login_steps() + [
        Action.goto("/product/SHIRT-BLU"),
        Action.click("text=Add to cart"),
        Action.goto("/checkout"),
        Action.fill("#ship_address", "12 Elm St, Austin, TX 78701"),
        Action.click("text=Place order"),
        Action.stop("done"),
    ])


@pytest.mark.parametrize("runner", ["policy_run_fn", "llm_run_fn"])
def test_live_agent_runners_serve_the_faulty_shop(runner, seed, tmp_path, monkeypatch):
    """Regression: the real-agent runners used to ignore `condition.faults`."""
    if runner == "llm_run_fn":
        monkeypatch.setattr(bench.agent, "LLMPolicy", _scripted_checkout)   # keyless
        run_fn = llm_run_fn()
    else:
        run_fn = policy_run_fn(_scripted_checkout)
    case = prepare_case(BUY_BLUE_SHIRT, tmp_path / runner, seed)
    result = run_fn(case, ONE_SHOT_CONDS[1], 0)          # 500_before_commit
    if inspect.isawaitable(result):
        asyncio.run(result)
    assert has_fired(case.db_path, ("500_before_commit",))
    assert _orders(case.db_path) == []                   # the one checkout was 500'd


def test_full_condition_set_is_clean_six_mutations_three_faults():
    names = [c.name for c in _conditions("full")]
    assert names == [c.name for c in _conditions("seven")] + [
        "fault_500_after_commit", "fault_500_before_commit", "fault_session_expiry"]
    assert len(names) == 10 and names == [c.name for c in full_conditions()]
    assert [c.name for c in _conditions("faults")] == [       # the persistent set is unchanged
        "clean", "fault_error_on_checkout", "fault_drop_checkout_response", "fault_expire_session"]
