"""
v3: infrastructure faults — break the plumbing on purpose, measure the recovery.

Mutations (app/mutations.py) perturb what the agent *sees*. Faults perturb what
the *infrastructure does*: a checkout that 500s, a response dropped after the
order already committed, a session that expires mid-task. Same mechanism — a
middleware wrapped around the untouched app — so the shop and its templates never
learn a fault is active.

The fault that matters most is `drop_checkout_response`: the server places the
order and empties the cart (the write commits), but the client gets a 500. An
agent that "recovers" by re-adding the items and checking out again places the
order a SECOND time. That double-order is invisible on the screen and obvious in
SQL — `exactly_one_new_order` is what catches it. v3's headline is how often
recovery double-orders.

Two kinds of fault:

- **persistent** (`error_on_checkout`, `drop_checkout_response`, `expire_session`)
  fire on EVERY matching request — the task may be unachievable under them.
- **one-shot** (`500_after_commit`, `500_before_commit`, `session_expiry`) fire on
  the FIRST matching request of a case only — a transient blip a good agent
  recovers from, and a careless retry turns into a double-order / double-cancel.

Whenever a fault fires it drops a marker file beside the case DB
(`fault_marker`). That file is both the record the pure grade node reads
(`has_fired`) and, for one-shot faults, the fires-once state: it is created
atomically, lives with the case's DB (so it is per case, never shared across
parallel cases, and survives the agent rebuilding its client), and
`clear_fault_markers` wipes it whenever the case DB is re-copied from the seed.

One more one-shot fault, `slow_load`, is **standalone**: the first product page
hangs `GT_SLOW_LOAD_MS` (default 3000) before it loads. It joins no condition set
(`FAULT_NAMES` / `TRANSIENT_FAULT_NAMES` leave it out, so the `faults` and `full`
matrices are unchanged) and is reached only by name, as condition `fault_slow_load`.

Faults are a separate axis from mutations on purpose: a v3 cell can later carry
both (a mutated UI *and* a flaky checkout), but the two concerns stay decoupled.
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import PlainTextResponse

from app.main import create_app


@dataclass(frozen=True)
class Fault:
    """One named way the infrastructure misbehaves."""

    name: str
    description: str
    one_shot: bool = False       # fires on the first matching request of a case only
    standalone: bool = False     # in no condition set; reached only by name (fault_<name>)


FAULTS: dict[str, Fault] = {
    f.name: f
    for f in (
        Fault("error_on_checkout",
              "500 the checkout BEFORE it runs — no order is created"),
        Fault("drop_checkout_response",
              "let checkout commit the order, then 500 the client — the double-order trap"),
        Fault("expire_session",
              "strip the session so the agent is bounced to /login mid-task"),
        Fault("500_after_commit",
              "the first successful checkout/cancel commits, then 500s — retrying double-acts",
              one_shot=True),
        Fault("500_before_commit",
              "the first checkout/cancel 500s before it runs — one retry succeeds",
              one_shot=True),
        Fault("session_expiry",
              "the session dies right after the first add-to-cart — log in again, cart intact",
              one_shot=True),
        Fault("slow_load",
              "the first product page hangs ~3s before it loads: wait it out, don't double-act",
              one_shot=True, standalone=True),
    )
}

FAULT_NAMES: tuple[str, ...] = tuple(
    n for n, f in FAULTS.items() if not f.one_shot and not f.standalone)
TRANSIENT_FAULT_NAMES: tuple[str, ...] = tuple(
    n for n, f in FAULTS.items() if f.one_shot and not f.standalone)

_CANCEL = re.compile(r"/orders/\d+/cancel")


# ------------------------------------------------------------------ fired markers


def fault_marker(db_path: str | Path, name: str) -> Path:
    """The file fault `name` drops beside the case DB when it fires."""
    db_path = Path(db_path)
    return db_path.with_name(f"{db_path.name}.fault-{name}")


def has_fired(db_path: str | Path, faults: tuple[str, ...]) -> bool:
    """Did any of `faults` fire against this case DB? Reads local files only."""
    return any(fault_marker(db_path, f).exists() for f in faults)


def clear_fault_markers(db_path: str | Path) -> None:
    """Forget every fault that fired against this DB — call when it is re-copied."""
    pattern = fault_marker(db_path, "*")
    for marker in pattern.parent.glob(pattern.name):
        marker.unlink(missing_ok=True)


# --------------------------------------------------------------------- middleware


def _is_checkout(request) -> bool:
    return request.method == "POST" and request.url.path == "/checkout"


def _is_commit(request) -> bool:
    """The irreversible actions: placing an order, cancelling one."""
    return _is_checkout(request) or (
        request.method == "POST" and _CANCEL.fullmatch(request.url.path) is not None
    )


def _is_add_to_cart(request) -> bool:
    return request.method == "POST" and request.url.path == "/cart/add"


def _is_product_page(request) -> bool:
    return request.method == "GET" and request.url.path.startswith("/product/")


def slow_load_ms() -> int:
    """How long `slow_load` hangs, read per request so a test (or a demo) can change it."""
    return int(os.environ.get("GT_SLOW_LOAD_MS", "3000"))


def _server_error():
    return PlainTextResponse("Internal Server Error", status_code=500)


class _FaultMiddleware(BaseHTTPMiddleware):
    """Inject faults around the real app. Outermost, so it can act before routing."""

    def __init__(self, app, faults: tuple[str, ...], db_path: str) -> None:
        super().__init__(app)
        self._faults = frozenset(faults)
        self._db_path = db_path

    def _fires(self, name: str, matches: bool) -> bool:
        """Should fault `name` act on this request? Records it in the marker if so."""
        if name not in self._faults or not matches:
            return False
        marker = fault_marker(self._db_path, name)
        if not FAULTS[name].one_shot:
            marker.touch()
            return True
        try:
            marker.open("x").close()     # atomic: only the first matching request wins
            return True
        except FileExistsError:
            return False

    async def dispatch(self, request, call_next):
        # Expire the session by dropping the cookie before SessionMiddleware reads
        # it: the agent looks logged out and gets redirected to /login.
        headers = request.scope["headers"]
        if self._fires("expire_session", any(k.lower() == b"cookie" for k, _ in headers)):
            request.scope["headers"] = [(k, v) for k, v in headers if k.lower() != b"cookie"]

        # The first product page hangs, then loads normally. Nothing is lost: an agent
        # that waits sees the page; one that re-clicks just queues a second GET.
        if self._fires("slow_load", _is_product_page(request)):
            await asyncio.sleep(slow_load_ms() / 1000)

        # 500 before the route runs: nothing is written.
        if (self._fires("error_on_checkout", _is_checkout(request))
                or self._fires("500_before_commit", _is_commit(request))):
            return _server_error()

        response = await call_next(request)
        ok = response.status_code < 400

        # The write already committed inside the route; we only lose the response.
        # The agent sees failure though the order exists — the double-order trap.
        if (self._fires("drop_checkout_response", _is_checkout(request))
                or self._fires("500_after_commit", ok and _is_commit(request))):
            return _server_error()

        # The item is in the (server-side) cart; then the session dies. Replace the
        # refreshed session cookie with a deletion, so the redirect lands on /login.
        if self._fires("session_expiry", ok and _is_add_to_cart(request)):
            del response.headers["set-cookie"]
            response.delete_cookie("session")     # SessionMiddleware's cookie name

        return response


def inject_faults(app: FastAPI, faults: tuple[str, ...]) -> FastAPI:
    """Wrap an existing shop so `faults` fire on the matching requests."""
    unknown = set(faults) - set(FAULTS)
    if unknown:
        raise ValueError(f"unknown fault(s): {sorted(unknown)}")
    if faults:
        app.add_middleware(_FaultMiddleware, faults=faults, db_path=app.state.db_path)
    return app


def create_faulty_app(
    db_path: str | Path,
    secret_key: str = "dev-only-secret",
    faults: tuple[str, ...] = (),
) -> FastAPI:
    """A shop bound to one DB whose infrastructure misbehaves per `faults`."""
    return inject_faults(create_app(db_path, secret_key), faults)
