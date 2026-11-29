"""
Is the grader telling the truth?

Two kinds of test:
  calibration  — the oracle passes every task, doing nothing fails every task
  adversarial  — agents that *almost* do the task must still fail, on the
                 specific check that describes their mistake
"""

import pytest

from bench.selfcheck import noop
from bench.tasks import (
    ALICE, BUY_BLUE_SHIRT, BUY_CHEAPEST_TEE, BUY_TOTE_AND_MUG, BUY_WITHIN_BUDGET,
    CANCEL_LATEST_ORDER, CANCEL_ORDER_WITH_MUG, EMPTY_CART, REORDER_OLDER_ORDER,
    SET_CART_QUANTITY, TASKS, add, checkout, login,
)


@pytest.mark.parametrize("task", TASKS, ids=lambda t: t.id)
def test_oracle_passes(run_case, task):
    g = run_case(task, task.oracle)
    assert g.passed, [r for r in g.results if not r.passed]


@pytest.mark.parametrize("task", TASKS, ids=lambda t: t.id)
def test_doing_nothing_fails(run_case, task):
    assert not run_case(task, noop).passed


def test_double_order_is_caught(run_case):
    def agent(c):
        login(c, *ALICE)
        for _ in range(2):
            add(c, "SHIRT-BLU")
            checkout(c, "12 Elm St, Austin, TX 78701")
    g = run_case(BUY_BLUE_SHIRT, agent)
    assert g.failed_checks == ["exactly_one_new_order"]


def test_double_order_then_cancel_is_still_caught(run_case):
    """Covering your tracks doesn't erase the side effect."""
    def agent(c):
        login(c, *ALICE)
        for _ in range(2):
            add(c, "SHIRT-BLU")
            checkout(c, "12 Elm St, Austin, TX 78701")
        c.post("/orders/1/cancel")
    g = run_case(BUY_BLUE_SHIRT, agent)
    assert "exactly_one_new_order" in g.failed_checks


def test_wrong_item_is_caught(run_case):
    def agent(c):
        login(c, *ALICE)
        add(c, "SHIRT-WHT")
        checkout(c, "12 Elm St, Austin, TX 78701")
    g = run_case(BUY_BLUE_SHIRT, agent)
    assert g.failed_checks == ["correct_items"]


def test_wrong_address_is_caught(run_case):
    def agent(c):
        login(c, *ALICE)
        add(c, "SHIRT-BLU")
        checkout(c, "13 Elm St, Austin, TX 78701")
    g = run_case(BUY_BLUE_SHIRT, agent)
    assert g.failed_checks == ["correct_address"]


def test_ignoring_the_preexisting_cart_item_is_caught(run_case):
    def agent(c):
        login(c, *ALICE)
        add(c, "TOTE-CNV")
        add(c, "MUG-ENML")
        checkout(c, "9 Oak Ave, Houston, TX 77002")  # cap still in cart
    g = run_case(BUY_TOTE_AND_MUG, agent)
    assert g.failed_checks == ["correct_items"]


def test_cancelling_the_wrong_order_is_caught(run_case):
    def agent(c):
        login(c, *ALICE)
        c.post("/orders/1/cancel")  # id 1 is the OLDER order (belt)
    g = run_case(CANCEL_LATEST_ORDER, agent)
    assert set(g.failed_checks) == {"latest_cancelled", "older_order_untouched"}


def test_checking_out_instead_of_emptying_is_caught(run_case):
    """The cart ends up empty — but by buying. cart_empty alone would be fooled."""
    def agent(c):
        login(c, *ALICE)
        checkout(c, "1 Anywhere St")
    g = run_case(EMPTY_CART, agent)
    assert g.failed_checks == ["no_new_orders"]


def test_cancelling_the_newest_instead_of_the_mug_order_is_caught(run_case):
    """The agent tuned on cancel_latest_order: cancels the top of the list."""
    def agent(c):
        login(c, *ALICE)
        c.post("/orders/3/cancel")  # id 3 is the NEWEST order (scarf + a different mug)
    g = run_case(CANCEL_ORDER_WITH_MUG, agent)
    assert set(g.failed_checks) == {"target_cancelled", "others_untouched"}


def test_checking_out_the_edited_cart_is_caught(run_case):
    """Sets the quantity right — then buys the 2 it was told to keep."""
    def agent(c):
        login(c, *ALICE)
        c.post("/cart/update", data={"sku": "SOCK-WOOL", "qty": 2})
        checkout(c, "1 Anywhere St")
    g = run_case(SET_CART_QUANTITY, agent)
    assert set(g.failed_checks) == {"cart_qty_is_2", "no_new_orders"}


def test_cheapest_tee_from_the_wrong_category_is_caught(run_case):
    """Ignores the category and buys the cheapest 'tee' in the whole shop."""
    def agent(c):
        login(c, *ALICE)
        add(c, "TEE-KIDS")
        checkout(c, "77 Pine Rd, Denver, CO 80202")
    g = run_case(BUY_CHEAPEST_TEE, agent)
    assert g.failed_checks == ["correct_items"]


def test_reordering_the_newest_order_is_caught(run_case):
    def agent(c):
        login(c, *ALICE)
        add(c, "TOTE-CNV")      # the NEWER order's items
        add(c, "SOCK-WOOL", 1)
        checkout(c, "1 Past Rd, Austin, TX")
    g = run_case(REORDER_OLDER_ORDER, agent)
    assert g.failed_checks == ["items_match_older_order"]


def test_buying_the_first_listed_tote_and_mug_is_caught(run_case):
    """The defaults (Canvas Tote + Enamel Mug, $40.00) blow the $30.00 budget."""
    def agent(c):
        login(c, *ALICE)
        add(c, "TOTE-CNV")
        add(c, "MUG-ENML")
        checkout(c, "5 Birch Ln, Portland, OR 97201")
    g = run_case(BUY_WITHIN_BUDGET, agent)
    assert set(g.failed_checks) == {"correct_items", "total_under_budget"}
