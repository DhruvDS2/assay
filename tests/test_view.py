"""
The run view (bench/view.py) is the one data shape the report and dashboard render.
Built from a real run's trial records, never from sample numbers.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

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


# Fault / recovery events, checked against the recorded opus run (real trial records).
_OPUS = Path(__file__).resolve().parent.parent / "results" / "2026-12-01-adaptive" / "opus.trace.jsonl"


def _cell(task, condition, status):
    rec = next(r for r in load_trials(_OPUS)
               if (r["task"], r["condition"], r["status"]) == (task, condition, status) and r.get("fault_fired"))
    return run_view([rec], agent="opus")["cells"][f"{task}--{condition}"]["trials"][0]


def test_after_commit_recovery_gets_fault_then_recovery():
    t = _cell("buy_socks_x3", "fault_500_after_commit", "passed")
    assert (t["fault"], t["fault_step"], t["recovery_step"]) == ("500_after_commit", 9, 10)
    assert t["steps"][9]["label"] == "Place order" and t["steps"][9]["event"] == "fault"
    assert "already committed" in t["steps"][9]["event_note"]
    assert t["steps"][10]["event"] == "recovery" and "/orders" in t["steps"][10]["event_note"]
    assert [s["tone"] for s in t["steps"]] == ["ok"] * len(t["steps"])      # tones untouched


def test_failed_session_expiry_gets_fault_but_no_recovery():
    t = _cell("buy_cheapest_tee", "fault_session_expiry", "failed")
    assert t["fault_step"] == 6 and t["recovery_step"] is None
    assert t["steps"][6]["event_note"] == "session expired, bounced to /login"
    assert [s.get("event") for s in t["steps"]].count("fault") == 1
    assert "recovery" not in [s.get("event") for s in t["steps"]]


def test_clean_and_unfired_trials_get_no_events():
    recs = load_trials(_OPUS)
    quiet = [r for r in recs if not r["condition"].startswith("fault_")] + \
            [r for r in recs if r["condition"].startswith("fault_") and not r.get("fault_fired")]
    assert quiet
    view = run_view(quiet, agent="opus")
    for cell in view["cells"].values():
        assert cell["faults"] == 0
        for t in cell["trials"]:
            assert t["fault_step"] is None and t["recovery_step"] is None
            assert not any("event" in s for s in t["steps"])


def test_slow_load_marks_first_product_page_and_waits_it_out():
    steps = [{"action": "goto", "url": "/", "target": "/"},
             {"action": "click", "url": "/", "target": "text=Wool Socks", "label": "Wool Socks"},
             {"action": "click", "url": "/product/SOCK-WOOL", "target": "text=Add to cart", "label": "Add to cart"},
             {"action": "click", "url": "/cart", "target": "text=Proceed", "label": "Proceed"}]
    rec = {"task": "buy_socks_x3", "condition": "fault_slow_load", "trial": 0, "status": "passed",
           "checks": [], "steps": steps, "final": "", "fault_fired": True}
    t = run_view([rec], agent="x")["cells"]["buy_socks_x3--fault_slow_load"]["trials"][0]
    assert (t["fault_step"], t["recovery_step"]) == (2, 3)
    assert t["steps"][3]["event_note"] == "waited it out"
