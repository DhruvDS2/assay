"""
The run view (bench/view.py) is the one data shape the report and dashboard render.
Built from a real run's trial records, never from sample numbers.
"""

from __future__ import annotations

import asyncio
import json

from bench.hardened import hardened_recovery_run_fn
from bench.run import CLEAN, run_matrix
from bench.tasks import CANCEL_LATEST_ORDER, EMPTY_CART
from bench.ui import document, heat_level
from bench.view import load_trials, run_view, trials_from_summary


def test_view_is_built_from_the_run_results(tmp_path):
    summary, _ = asyncio.run(run_matrix((CANCEL_LATEST_ORDER, EMPTY_CART), (CLEAN,), 2,
                                        root=tmp_path / "m", run_fn=hardened_recovery_run_fn()))
    saved = tmp_path / "r.trace.jsonl"
    saved.write_text(summary.trace_jsonl())
    assert load_trials(saved) == trials_from_summary(summary)        # file round-trips

    view = run_view(load_trials(saved), agent="hardened")
    json.dumps(view)                                                  # JSON-able for the dashboard
    t = view["totals"]
    assert (t["planned"], t["passed"], t["reliable_cells"], t["cells"]) == (4, 2, 1, 2)
    assert t["pass_rate"] == summary.passed / summary.planned
    assert view["tasks"] == ["empty_cart", "cancel_latest_order"]     # worst first
    assert view["cost"] is None and view["delta"] is None             # unknown stays unknown

    cell = view["cells"]["cancel_latest_order--clean"]
    assert (cell["passed"], cell["planned"], cell["description"]) == (2, 2, "the unmodified shop")
    trial = cell["trials"][0]
    assert all(c["passed"] for c in trial["checks"]) and trial["final"].startswith("verified")
    assert {s["tone"] for s in trial["steps"]} == {"ok"}
    assert any(s.get("label") == "Email" for s in trial["steps"])


def test_design_assets_and_heat_bands():
    page = document("t", "<p>x</p>")
    assert "--heat-3-bg" in page and "prefers-reduced-motion" in page and "data-drawer-host" in page
    assert [heat_level(p, 3) for p in (3, 2, 1, 0)] == [3, 2, 1, 0]
