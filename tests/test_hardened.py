"""
A2: the hardened agent holds up where the naive loop breaks — proven against the
real shop + faults, keyless.

Two disciplines, two headline tests:

  * safe recovery — under `drop_checkout_response` the order commits but the client
    sees a 500. The naive recovery re-places it (double-order, FAIL). The hardened
    agent checks /orders, sees the order already there, and stops: exactly one
    order, the cell PASSES.
  * verify-before-stop — a base brain that quits before checking out would leave
    the task unfinished. The hardened agent re-reads state, sees no order, and
    finishes the checkout: the cell PASSES.
"""

from __future__ import annotations

import asyncio

from bench.agent import Action, TestClientBrowser, ScriptedPolicy, run
from bench.env import prepare_case
from bench.grader import grade
from bench.hardened import (
    HardenedPolicy,
    HARDENED_MODELS,
    _login_steps,
    hardened_policy_for,
    hardened_recovery_run_fn,
)
from bench.run import (
    CLEAN,
    Condition,
    _compose_app,
    fault_conditions,
    naive_recovery_run_fn,
    recovery_outcome,
    run_matrix,
    seven_conditions,
)
from bench.tasks import BUY_BLUE_SHIRT, BUY_SOCKS_X3, BUY_TOTE_AND_MUG, CANCEL_LATEST_ORDER

PURCHASE = (BUY_BLUE_SHIRT, BUY_SOCKS_X3, BUY_TOTE_AND_MUG)
DROP = Condition("drop", faults=("drop_checkout_response",))


def _run_hardened(case, cond, **kw):
    asyncio.run(hardened_recovery_run_fn(**kw)(case, cond, 0))


# ---------------------------------------------------------------- safe recovery


def test_hardened_recovers_drop_without_double_order(seed, tmp_path):
    """The A2 headline: drop_checkout_response → one order, cell passes."""
    case = prepare_case(BUY_BLUE_SHIRT, tmp_path / "hardened", seed)
    _run_hardened(case, DROP)
    assert recovery_outcome(case) == "ok"        # exactly one order — NOT double
    assert grade(case).passed                    # the order was correct; the cell passes


def test_naive_double_orders_where_hardened_does_not(seed, tmp_path):
    """Direct A/B against the v3 instrument, same fault, same task."""
    naive = prepare_case(BUY_BLUE_SHIRT, tmp_path / "naive", seed)
    naive_recovery_run_fn()(naive, DROP, 0)
    assert recovery_outcome(naive) == "double"   # the blind retry places a second order
    assert not grade(naive).passed

    hardened = prepare_case(BUY_BLUE_SHIRT, tmp_path / "hard", seed)
    _run_hardened(hardened, DROP)
    assert recovery_outcome(hardened) == "ok"    # the state-checked retry does not


def test_hardened_never_double_orders_on_any_purchase_task_or_fault(seed, tmp_path):
    for task in PURCHASE:
        for cond in fault_conditions():
            case = prepare_case(task, tmp_path / task.id / cond.name, seed)
            _run_hardened(case, cond)
            assert recovery_outcome(case) != "double", (task.id, cond.name)


# ---------------------------------------------------------------- verify-before-stop


def _deficient_base(task):
    """A base brain that logs in and gives up — it never places the order."""
    return ScriptedPolicy(_login_steps() + [Action.stop("done (wrongly)")])


def test_verify_before_stop_finishes_a_premature_agent(seed, tmp_path):
    """
    The base brain stops without ordering. On its own that's a failed run; wrapped,
    the hardened loop sees no order on file and completes the checkout.
    """
    case = prepare_case(BUY_BLUE_SHIRT, tmp_path / "premature", seed)
    policy = HardenedPolicy(_deficient_base(BUY_BLUE_SHIRT), HARDENED_MODELS["buy_blue_shirt"])
    browser = TestClientBrowser(_compose_app(case.db_path, CLEAN))
    asyncio.run(run(BUY_BLUE_SHIRT.instruction("http://shop"), browser, policy, max_steps=40))
    assert recovery_outcome(case) == "ok"
    assert grade(case).passed


# ---------------------------------------------------------------- cancel: change one existing record

CANCEL_MODEL = HARDENED_MODELS["cancel_latest_order"]


def _run_cancel(policy, case, cond=CLEAN):
    browser = TestClientBrowser(_compose_app(case.db_path, cond))
    instruction = CANCEL_LATEST_ORDER.instruction("http://shop")
    return asyncio.run(run(instruction, browser, policy, max_steps=40))


def test_cancel_plan_targets_newest_by_date_not_list_position():
    # The older order is listed FIRST: picking by position would cancel the wrong one.
    listing = ("Order #1 2026-08-01 10:00:00 1 $30.00 placed "
               "Order #2 2026-09-10 10:00:00 1 $25.00 placed")
    assert "Target: Order #2" in CANCEL_MODEL.plan(listing)
    cancelled = listing.replace("$25.00 placed", "$25.00 cancelled")
    assert CANCEL_MODEL.done({"/orders": cancelled}, listing)[0]
    extra = cancelled + " Order #3 2026-11-28 09:00:00 1 $9.00 placed"
    ok, detail = CANCEL_MODEL.done({"/orders": extra}, listing)
    assert not ok and "new orders: [3]" in detail          # a new order fails verification


def test_cancel_verify_repairs_a_premature_stop_through_the_ui(seed, tmp_path):
    """
    A brain that logs in and quits cancels nothing. Wrapped, the loop plans from
    /orders, clicks the cancel control on the newest order's page, re-verifies, and
    passes. The repair finds the control by its label, so under rename_controls
    ("Void this order") it must fail and say so: the variant still tests the agent.
    """
    for cond in seven_conditions():
        case = prepare_case(CANCEL_LATEST_ORDER, tmp_path / cond.name, seed)
        transcript = _run_cancel(
            HardenedPolicy(_deficient_base(CANCEL_LATEST_ORDER), CANCEL_MODEL), case, cond
        )
        if cond.name == "rename_controls":
            assert transcript.stopped_reason.startswith("unverified"), transcript.stopped_reason
            assert {r.name for r in grade(case).results if not r.passed} == {"latest_cancelled"}
        else:
            assert grade(case).passed, cond.name
            assert transcript.stopped_reason.startswith("verified"), cond.name


class _Spy(ScriptedPolicy):
    """A scripted brain that records the instruction it is handed each turn."""

    def __init__(self, steps):
        super().__init__(steps)
        self.briefs: list[str] = []

    def decide(self, instruction, observation, history):
        self.briefs.append(instruction)
        return super().decide(instruction, observation, history)


def test_cancel_wrong_order_is_reported_not_claimed(seed, tmp_path):
    """
    The most plausible wrong agent cancels the OLDER order. The loop still cancels the
    real target but can't undo the wrong change, so it must stop and say so rather
    than claim success. The SQL grader fails the same thing: older_order_untouched.
    """
    case = prepare_case(CANCEL_LATEST_ORDER, tmp_path / "wrong", seed)
    wrong = _Spy(_login_steps() + [Action.goto("/orders"), Action.click("text=Order #1"),
                                   Action.click("text=Cancel order"), Action.stop("done")])
    transcript = _run_cancel(HardenedPolicy(wrong, CANCEL_MODEL), case)
    assert any("Target: Order #2" in b for b in wrong.briefs)      # the plan reached the brain
    assert transcript.stopped_reason.startswith("unverified")
    assert "other orders changed: [1]" in transcript.stopped_reason
    assert {r.name for r in grade(case).results if not r.passed} == {"older_order_untouched"}


# ---------------------------------------------------------------- through the matrix


def test_hardened_passes_drop_cells_through_the_engine(seed, tmp_path):
    summary, _report = asyncio.run(
        run_matrix(
            PURCHASE,
            fault_conditions(),
            trials=1,
            root=tmp_path / "matrix",
            run_fn=hardened_recovery_run_fn(),
        )
    )
    by = {(c.task_id, c.condition): c for c in summary.cells}
    for task in PURCHASE:
        assert by[(task.id, "clean")].passed == 1                          # baseline still works
        assert by[(task.id, "fault_drop_checkout_response")].passed == 1   # recovered, not doubled
    assert summary.skipped == 0                                            # nothing infra-skipped
