"""
Each task's shortest correct run as page actions, starting from the login page: the
oracle's route through the UI instead of straight to the endpoints. A step is
(label, text): act on the first element whose visible label contains `label`, typing
`text` when it's a field. tests/test_rl_env.py plays every route through AssayEnv and
checks that it passes, so the lengths below are real paths, not guesses.

`step_budget` turns a route into a run's step limit: the shortest path plus SLACK,
never under MAX_STEPS. A long task (tote + mug: 13 moves for the LLM agent) gets room
for a detour instead of failing on the cap.
"""

from __future__ import annotations

from bench.agent import MAX_STEPS
from bench.tasks import ALICE

SLACK = 5
LOGIN = (("Email", ALICE[0]), ("Password", ALICE[1]), ("Log in", ""))
_CHECKOUT = ("Proceed to checkout", "")

ROUTES: dict[str, tuple[tuple[str, str], ...]] = {
    "buy_blue_shirt": LOGIN + (("Blue Oxford Shirt", ""), ("Add to cart", ""), _CHECKOUT,
                               ("Shipping address", "12 Elm St, Austin, TX 78701"), ("Place order", "")),
    "buy_socks_x3": LOGIN + (("Wool Socks", ""), ("Quantity", "3"), ("Add to cart", ""), _CHECKOUT,
                             ("Shipping address", "400 Main St, Dallas, TX 75201"), ("Place order", "")),
    "buy_tote_and_mug": LOGIN + (("Canvas Tote", ""), ("Add to cart", ""), ("Assay Shop", ""),
                                 ("Enamel Mug", ""), ("Add to cart", ""), ("Remove Black Cap", ""), _CHECKOUT,
                                 ("Shipping address", "9 Oak Ave, Houston, TX 77002"), ("Place order", "")),
    "cancel_latest_order": LOGIN + (("Orders", ""), ("Order #2", ""), ("Cancel order", "")),
    "empty_cart": LOGIN + (("Cart", ""), ("Empty cart", "")),
    "cancel_order_with_mug": LOGIN + (("Orders", ""), ("Order #2", ""), ("Cancel order", "")),
    "set_cart_quantity": LOGIN + (("Cart", ""), ("Quantity for Wool Socks", "2"), ("Update", "")),
    # /categories (where the agent learns which tees are T-shirts) has no link; the
    # route buys the answer, Pocket Tee, and the slack covers a goto to read it.
    "buy_cheapest_tee": LOGIN + (("Pocket Tee", ""), ("Add to cart", ""), _CHECKOUT,
                                 ("Shipping address", "77 Pine Rd, Denver, CO 80202"), ("Place order", "")),
    "reorder_older_order": LOGIN + (("Orders", ""), ("Order #1", ""), ("Assay Shop", ""), ("Enamel Mug", ""),
                                    ("Add to cart", ""), ("Assay Shop", ""), ("Wool Socks", ""), ("Quantity", "2"),
                                    ("Add to cart", ""), _CHECKOUT, ("Shipping address", "1 Past Rd, Austin, TX"),
                                    ("Place order", "")),
    "buy_within_budget": LOGIN + (("Jute Tote", ""), ("Add to cart", ""), ("Assay Shop", ""),
                                  ("Stoneware Mug", ""), ("Add to cart", ""), _CHECKOUT,
                                  ("Shipping address", "5 Birch Ln, Portland, OR 97201"), ("Place order", "")),
}

# Where a run starts, as moves added to (or saved from) the route: the LLM agent opens
# on a blank page and needs a goto; the RL env opens on the login page, or past it.
_START = {"blank": 1, "login": 0, "logged_in": -len(LOGIN)}


def step_budget(task_id: str, *, start: str = "blank") -> int:
    """Steps allowed for one run of a task: its shortest path from `start` plus SLACK,
    at least MAX_STEPS. A task with no route (a customer's own) gets MAX_STEPS."""
    route = ROUTES.get(task_id)
    if route is None:
        return MAX_STEPS
    return max(MAX_STEPS, len(route) + _START[start] + SLACK)
