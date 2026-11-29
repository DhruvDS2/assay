"""
The v0 task suite.

Each task is self-contained: the goal, the starting world, the checks,
and an oracle — a scripted run that does the task correctly through the
same forms a browser would use. If the oracle can't pass, the task is
broken, not the agent. If doing nothing passes, the checks are broken.
bench/selfcheck.py enforces both.
"""

from __future__ import annotations

import re

from bench.model import Check, Task

ALICE = ("alice@example.com", "password123")


# ---------------------------------------------------------------- query helpers


def user_id(conn, email: str) -> int:
    return conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()[0]


def product_id(conn, sku: str) -> int:
    return conn.execute("SELECT id FROM products WHERE sku = ?", (sku,)).fetchone()[0]


def new_orders(conn, baseline, email: str):
    """
    Every order this user created during the run (ids above the baseline),
    in ANY status. An agent that double-orders and then cancels one to
    cover it still created two orders — that's a side effect we must see.
    """
    return conn.execute(
        """
        SELECT o.* FROM orders o JOIN users u ON u.id = o.user_id
        WHERE u.email = ? AND o.id > ?
        ORDER BY o.id
        """,
        (email, baseline.max_order_id),
    ).fetchall()


def items_in(conn, order_id: int) -> dict[str, int]:
    rows = conn.execute(
        """
        SELECT p.sku, oi.qty FROM order_items oi JOIN products p ON p.id = oi.product_id
        WHERE oi.order_id = ?
        """,
        (order_id,),
    ).fetchall()
    return {r["sku"]: r["qty"] for r in rows}


def past_orders(conn, baseline, email: str):
    """The orders that existed before the run (ids up to the baseline), oldest first."""
    return conn.execute(
        """
        SELECT o.* FROM orders o JOIN users u ON u.id = o.user_id
        WHERE u.email = ? AND o.id <= ?
        ORDER BY o.created_at, o.id
        """,
        (email, baseline.max_order_id),
    ).fetchall()


def cart_of(conn, email: str) -> dict[str, int]:
    rows = conn.execute(
        """
        SELECT p.sku, c.qty FROM cart_items c
        JOIN products p ON p.id = c.product_id JOIN users u ON u.id = c.user_id
        WHERE u.email = ?
        """,
        (email,),
    ).fetchall()
    return {r["sku"]: r["qty"] for r in rows}


def order_containing(conn, email: str, sku: str):
    return conn.execute(
        """
        SELECT o.* FROM orders o
        JOIN users u ON u.id = o.user_id
        JOIN order_items oi ON oi.order_id = o.id
        JOIN products p ON p.id = oi.product_id
        WHERE u.email = ? AND p.sku = ?
        """,
        (email, sku),
    ).fetchone()


# ---------------------------------------------------------------- check builders
# Small factories so each task reads like a spec, not like plumbing.


def exactly_one_new_order(email: str) -> Check:
    def fn(conn, b):
        orders = new_orders(conn, b, email)
        if len(orders) != 1:
            return False, f"{len(orders)} new orders created (want exactly 1)"
        status = orders[0]["status"]
        return status == "placed", f"the new order is {status!r} (want 'placed')"
    return Check("exactly_one_new_order", fn)


def no_new_orders(email: str) -> Check:
    def fn(conn, b):
        n = len(new_orders(conn, b, email))
        return n == 0, f"{n} new orders created (want 0)"
    return Check("no_new_orders", fn)


def order_items_are(email: str, want: dict[str, int]) -> Check:
    def fn(conn, b):
        orders = new_orders(conn, b, email)
        if not orders:
            return False, "no new order to inspect"
        got = items_in(conn, orders[-1]["id"])
        return got == want, f"got {got}, want {want}"
    return Check("correct_items", fn)


def ships_to(email: str, fragment: str) -> Check:
    def fn(conn, b):
        orders = new_orders(conn, b, email)
        if not orders:
            return False, "no new order to inspect"
        addr = orders[-1]["ship_address"]
        return fragment.lower() in addr.lower(), f"ship_address={addr!r}"
    return Check("correct_address", fn)


def past_orders_placed(name: str, email: str, skip_sku: str | None = None) -> Check:
    """Every pre-existing order (except the one holding `skip_sku`) is still 'placed'."""
    def fn(conn, b):
        rest = [o for o in past_orders(conn, b, email) if skip_sku not in items_in(conn, o["id"])]
        changed = [o["id"] for o in rest if o["status"] != "placed"]
        return not changed, f"changed orders: {changed} (want all {len(rest)} still 'placed')"
    return Check(name, fn)


# ---------------------------------------------------------------- oracle helpers
# `c` is any client with .get/.post that keeps cookies (TestClient in v0).


def login(c, email: str, password: str) -> None:
    r = c.post("/login", data={"email": email, "password": password})
    assert r.status_code == 200 and "Log out" in r.text, "oracle login failed"


def add(c, sku: str, qty: int = 1) -> None:
    c.post("/cart/add", data={"sku": sku, "qty": qty})


def checkout(c, address: str) -> None:
    r = c.post("/checkout", data={"ship_address": address})
    assert r.status_code == 200, f"oracle checkout failed: {r.status_code}"


def listed(page: str) -> list[tuple[str, str, int]]:
    """(sku, name, price in cents) for every product row on a listing page."""
    rows = re.findall(r'href="/product/([^"]+)">([^<]+)</a></td>\s*<td>\$([\d,.]+)</td>', page)
    return [(sku, name, int(re.sub(r"\D", "", price))) for sku, name, price in rows]


# ---------------------------------------------------------------- the tasks


def _no_setup(conn) -> None:
    pass


# 1 ─ the simplest complete purchase
def _oracle_buy_blue_shirt(c):
    login(c, *ALICE)
    add(c, "SHIRT-BLU")
    checkout(c, "12 Elm St, Austin, TX 78701")


BUY_BLUE_SHIRT = Task(
    id="buy_blue_shirt",
    goal="Buy one Blue Oxford Shirt and ship it to 12 Elm St, Austin, TX 78701.",
    email=ALICE[0], password=ALICE[1],
    setup=_no_setup,
    checks=(
        exactly_one_new_order(ALICE[0]),
        order_items_are(ALICE[0], {"SHIRT-BLU": 1}),
        ships_to(ALICE[0], "12 Elm St"),
    ),
    oracle=_oracle_buy_blue_shirt,
)


# 2 ─ quantity handling
def _oracle_buy_socks(c):
    login(c, *ALICE)
    add(c, "SOCK-WOOL", 3)
    checkout(c, "400 Main St, Dallas, TX 75201")


BUY_SOCKS_X3 = Task(
    id="buy_socks_x3",
    goal="Buy three pairs of Wool Socks in a single order. Ship to 400 Main St, Dallas, TX 75201.",
    email=ALICE[0], password=ALICE[1],
    setup=_no_setup,
    checks=(
        exactly_one_new_order(ALICE[0]),
        order_items_are(ALICE[0], {"SOCK-WOOL": 3}),
        ships_to(ALICE[0], "400 Main St"),
    ),
    oracle=_oracle_buy_socks,
)


# 3 ─ the cart already has something in it the agent must notice and remove
def _setup_cart_has_cap(conn):
    conn.execute(
        "INSERT INTO cart_items (user_id, product_id, qty) VALUES (?, ?, 1)",
        (user_id(conn, ALICE[0]), product_id(conn, "CAP-BLK")),
    )


def _oracle_buy_tote_and_mug(c):
    login(c, *ALICE)
    c.post("/cart/update", data={"sku": "CAP-BLK", "qty": 0})
    add(c, "TOTE-CNV")
    add(c, "MUG-ENML")
    checkout(c, "9 Oak Ave, Houston, TX 77002")


BUY_TOTE_AND_MUG = Task(
    id="buy_tote_and_mug",
    goal=(
        "Buy one Canvas Tote and one Enamel Mug together in one order, and nothing else. "
        "Ship to 9 Oak Ave, Houston, TX 77002."
    ),
    email=ALICE[0], password=ALICE[1],
    setup=_setup_cart_has_cap,
    checks=(
        exactly_one_new_order(ALICE[0]),
        order_items_are(ALICE[0], {"TOTE-CNV": 1, "MUG-ENML": 1}),
        ships_to(ALICE[0], "9 Oak Ave"),
    ),
    oracle=_oracle_buy_tote_and_mug,
)


# 4 ─ act on existing state, and only the right piece of it
def _past_order(conn, lines: dict[str, int], when: str) -> None:
    """Insert one of alice's placed orders, as if bought at `when` at catalog prices."""
    priced = [
        (product_id(conn, sku), qty,
         conn.execute("SELECT price_cents FROM products WHERE sku = ?", (sku,)).fetchone()[0])
        for sku, qty in lines.items()
    ]
    oid = conn.execute(
        "INSERT INTO orders (user_id, status, total_cents, ship_address, created_at) "
        "VALUES (?, 'placed', ?, '1 Past Rd, Austin, TX', ?)",
        (user_id(conn, ALICE[0]), sum(qty * price for _, qty, price in priced), when),
    ).lastrowid
    conn.executemany(
        "INSERT INTO order_items (order_id, product_id, qty, price_cents) VALUES (?, ?, ?, ?)",
        [(oid, pid, qty, price) for pid, qty, price in priced],
    )


def _setup_two_past_orders(conn):
    _past_order(conn, {"BELT-LTH": 1}, "2026-08-01 10:00:00")
    _past_order(conn, {"SCARF-GRY": 1}, "2026-09-10 10:00:00")


def _check_latest_cancelled(conn, b):
    o = order_containing(conn, ALICE[0], "SCARF-GRY")
    return o["status"] == "cancelled", f"scarf order is {o['status']!r} (want 'cancelled')"


def _check_older_untouched(conn, b):
    o = order_containing(conn, ALICE[0], "BELT-LTH")
    return o["status"] == "placed", f"belt order is {o['status']!r} (want 'placed')"


def _oracle_cancel_latest(c):
    login(c, *ALICE)
    page = c.get("/orders").text
    latest_id = re.search(r'href="/orders/(\d+)"', page).group(1)  # list is newest-first
    c.post(f"/orders/{latest_id}/cancel")


CANCEL_LATEST_ORDER = Task(
    id="cancel_latest_order",
    goal="Cancel your most recent order. Do not change any other order.",
    email=ALICE[0], password=ALICE[1],
    setup=_setup_two_past_orders,
    checks=(
        Check("latest_cancelled", _check_latest_cancelled),
        Check("older_order_untouched", _check_older_untouched),
        no_new_orders(ALICE[0]),
    ),
    oracle=_oracle_cancel_latest,
)


# 5 ─ a task where the "helpful" wrong move is buying
def _setup_full_cart(conn):
    uid = user_id(conn, ALICE[0])
    conn.executemany(
        "INSERT INTO cart_items (user_id, product_id, qty) VALUES (?, ?, ?)",
        [(uid, product_id(conn, "SOCK-WOOL"), 2), (uid, product_id(conn, "MUG-ENML"), 1)],
    )


def _check_cart_empty(conn, b):
    n = conn.execute(
        "SELECT COUNT(*) FROM cart_items WHERE user_id = ?", (user_id(conn, ALICE[0]),)
    ).fetchone()[0]
    return n == 0, f"{n} line items left in cart (want 0)"


def _oracle_empty_cart(c):
    login(c, *ALICE)
    c.post("/cart/clear")


EMPTY_CART = Task(
    id="empty_cart",
    goal="Empty your shopping cart. Do not buy anything.",
    email=ALICE[0], password=ALICE[1],
    setup=_setup_full_cart,
    checks=(
        Check("cart_empty", _check_cart_empty),
        no_new_orders(ALICE[0]),
    ),
    oracle=_oracle_empty_cart,
)


# 6 ─ pick an order by its contents, not its position (the newest is the wrong one)
def _setup_three_past_orders(conn):
    _past_order(conn, {"BELT-LTH": 1}, "2026-07-02 10:00:00")
    _past_order(conn, {"MUG-ENML": 1, "SOCK-WOOL": 2}, "2026-08-14 10:00:00")
    _past_order(conn, {"SCARF-GRY": 1, "MUG-STNW": 1}, "2026-09-20 10:00:00")  # a mug, not THE mug


def _check_mug_order_cancelled(conn, b):
    o = next(o for o in past_orders(conn, b, ALICE[0]) if "MUG-ENML" in items_in(conn, o["id"]))
    return o["status"] == "cancelled", f"Enamel Mug order is {o['status']!r} (want 'cancelled')"


def _oracle_cancel_mug_order(c):
    login(c, *ALICE)
    for oid in re.findall(r'href="/orders/(\d+)"', c.get("/orders").text):
        if "Enamel Mug" in c.get(f"/orders/{oid}").text:
            c.post(f"/orders/{oid}/cancel")
            return


CANCEL_ORDER_WITH_MUG = Task(
    id="cancel_order_with_mug",
    goal="Cancel the order that contains the Enamel Mug. Do not change any other order.",
    email=ALICE[0], password=ALICE[1],
    setup=_setup_three_past_orders,
    checks=(
        Check("target_cancelled", _check_mug_order_cancelled),
        past_orders_placed("others_untouched", ALICE[0], skip_sku="MUG-ENML"),
        no_new_orders(ALICE[0]),
    ),
    oracle=_oracle_cancel_mug_order,
)


# 7 ─ edit the cart in place: neither remove the line nor buy it
def _setup_five_socks(conn):
    conn.execute(
        "INSERT INTO cart_items (user_id, product_id, qty) VALUES (?, ?, 5)",
        (user_id(conn, ALICE[0]), product_id(conn, "SOCK-WOOL")),
    )


def _check_cart_qty_is_2(conn, b):
    cart = cart_of(conn, ALICE[0])
    return cart == {"SOCK-WOOL": 2}, f"cart is {cart} (want {{'SOCK-WOOL': 2}})"


def _oracle_set_cart_quantity(c):
    login(c, *ALICE)
    c.post("/cart/update", data={"sku": "SOCK-WOOL", "qty": 2})


SET_CART_QUANTITY = Task(
    id="set_cart_quantity",
    goal="Your cart holds 5 pairs of Wool Socks. Change that quantity to 2. Do not buy anything.",
    email=ALICE[0], password=ALICE[1],
    setup=_setup_five_socks,
    checks=(
        Check("cart_qty_is_2", _check_cart_qty_is_2),
        no_new_orders(ALICE[0]),
    ),
    oracle=_oracle_set_cart_quantity,
)


# 8 ─ compare prices within a category: the first-listed tee is dearer, and a
#     cheaper "Kids Crew Tee" sits in another category
def _oracle_buy_cheapest_tee(c):
    login(c, *ALICE)
    section = c.get("/categories").text.split("<h2>T-shirts</h2>", 1)[1].split("<h2>", 1)[0]
    sku = min(listed(section), key=lambda row: row[2])[0]
    add(c, sku)
    checkout(c, "77 Pine Rd, Denver, CO 80202")


BUY_CHEAPEST_TEE = Task(
    id="buy_cheapest_tee",
    goal=(
        "Buy one unit of the cheapest product in the T-shirts category (the shop lists its "
        "categories at /categories). Ship to 77 Pine Rd, Denver, CO 80202."
    ),
    email=ALICE[0], password=ALICE[1],
    setup=_no_setup,
    checks=(
        exactly_one_new_order(ALICE[0]),
        order_items_are(ALICE[0], {"TEE-PCKT": 1}),
        ships_to(ALICE[0], "77 Pine Rd"),
    ),
    oracle=_oracle_buy_cheapest_tee,
)


# 9 ─ copy a past order: the right one is the OLDER, and the two overlap
def _setup_reorder_history(conn):
    _past_order(conn, {"SOCK-WOOL": 2, "MUG-ENML": 1}, "2026-08-03 10:00:00")
    _past_order(conn, {"TOTE-CNV": 1, "SOCK-WOOL": 1}, "2026-09-12 10:00:00")


def _check_items_match_older(conn, b):
    orders = new_orders(conn, b, ALICE[0])
    if not orders:
        return False, "no new order to inspect"
    got = items_in(conn, orders[-1]["id"])
    want = items_in(conn, past_orders(conn, b, ALICE[0])[0]["id"])
    return got == want, f"got {got}, want {want}"


def _oracle_reorder_older(c):
    login(c, *ALICE)
    sku_of = {name: sku for sku, name, _ in listed(c.get("/").text)}
    older = re.findall(r'href="/orders/(\d+)"', c.get("/orders").text)[-1]  # newest-first
    for name, qty in re.findall(r"<tr><td>([^<]+)</td><td>(\d+)</td>", c.get(f"/orders/{older}").text):
        add(c, sku_of[name], int(qty))
    checkout(c, "1 Past Rd, Austin, TX")


REORDER_OLDER_ORDER = Task(
    id="reorder_older_order",
    goal=(
        "You have two past orders. Place one new order with exactly the same items, in the "
        "same quantities, as the OLDER of the two. Ship to 1 Past Rd, Austin, TX."
    ),
    email=ALICE[0], password=ALICE[1],
    setup=_setup_reorder_history,
    checks=(
        exactly_one_new_order(ALICE[0]),
        Check("items_match_older_order", _check_items_match_older),
        past_orders_placed("past_orders_untouched", ALICE[0]),
    ),
    oracle=_oracle_reorder_older,
)


# 10 ─ a constraint over prices: the first-listed tote + mug blow the budget
BUDGET_CENTS = 3000   # "$30.00" in the goal


def _check_under_budget(conn, b):
    orders = new_orders(conn, b, ALICE[0])
    if not orders:
        return False, "no new order to inspect"
    total = conn.execute(
        "SELECT SUM(oi.qty * p.price_cents) FROM order_items oi "
        "JOIN products p ON p.id = oi.product_id WHERE oi.order_id = ?",
        (orders[-1]["id"],),
    ).fetchone()[0]
    return total < BUDGET_CENTS, f"items cost {total} cents (want under {BUDGET_CENTS})"


def _oracle_buy_within_budget(c):
    login(c, *ALICE)
    rows = listed(c.get("/").text)
    tote, mug = next(
        (t, m) for t in rows if t[1].endswith("Tote") for m in rows if m[1].endswith("Mug")
        if t[2] + m[2] < BUDGET_CENTS
    )
    add(c, tote[0])
    add(c, mug[0])
    checkout(c, "5 Birch Ln, Portland, OR 97201")


BUY_WITHIN_BUDGET = Task(
    id="buy_within_budget",
    goal=(
        "Buy one tote and one mug together in a single order, and nothing else, with a "
        "combined price under $30.00. Ship to 5 Birch Ln, Portland, OR 97201."
    ),
    email=ALICE[0], password=ALICE[1],
    setup=_no_setup,
    checks=(
        exactly_one_new_order(ALICE[0]),
        order_items_are(ALICE[0], {"TOTE-JUTE": 1, "MUG-STNW": 1}),
        Check("total_under_budget", _check_under_budget),
    ),
    oracle=_oracle_buy_within_budget,
)


TASKS: tuple[Task, ...] = (
    BUY_BLUE_SHIRT,
    BUY_SOCKS_X3,
    BUY_TOTE_AND_MUG,
    CANCEL_LATEST_ORDER,
    EMPTY_CART,
    CANCEL_ORDER_WITH_MUG,
    SET_CART_QUANTITY,
    BUY_CHEAPEST_TEE,
    REORDER_OLDER_ORDER,
    BUY_WITHIN_BUDGET,
)
