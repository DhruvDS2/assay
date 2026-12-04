"""
B1 report, built from a real run: the hardened agent on the fault axis, so the
matrix holds honest passes AND failures. The page is self-contained, puts the worst
rows first, and shows every failure's ground-truth checks and step trace. Expected
values come from the RunSummary itself, never from numbers typed into the test.
"""

from __future__ import annotations

import asyncio
import re

import pytest

from bench.hardened import hardened_recovery_run_fn
from bench.report import main, render_report, render_summary, render_timeline, write_report
from bench.run import fault_conditions, naive_recovery_run_fn, run_matrix
from bench.tasks import BUY_BLUE_SHIRT, CANCEL_LATEST_ORDER
from bench.ui import esc
from bench.view import run_view, trials_from_summary

TASKS = (BUY_BLUE_SHIRT, CANCEL_LATEST_ORDER)


def _run(seed, root, run_fn):
    summary, _ = asyncio.run(run_matrix(TASKS, fault_conditions(), 2, root=root,
                                        seed_path=seed, run_fn=run_fn))
    return summary


@pytest.fixture(scope="module")
def summary(seed, tmp_path_factory):
    return _run(seed, tmp_path_factory.mktemp("report"), hardened_recovery_run_fn())


@pytest.fixture(scope="module")
def view(summary):
    return run_view(trials_from_summary(summary), agent="hardened")


def _panel(html: str, cell_id: str) -> str:
    start = html.index(f'<template id="panel-{cell_id}">')
    return html[start:html.index("</template>", start)]


def test_report_is_self_contained(view):
    html = render_report(view)
    assert html.startswith("<!doctype html>")
    assert "--heat-3-bg" in html and "data-drawer-host" in html     # tokens.css + motion.js inlined
    assert "http://" not in html and "https://" not in html          # nothing from another host
    assert " src=" not in html and "<link" not in html and "@import" not in html
    assert "hardened · full matrix" in html


def test_rows_render_worst_first(summary, view):
    order = re.findall(r'<th class="task" scope="row">([^<]+)</th>', render_summary(view))
    tally: dict[str, list[int]] = {}
    for c in summary.cells:
        t = tally.setdefault(c.task_id, [0, 0])
        t[0] += c.passed
        t[1] += c.planned
    rates = [tally[t][0] / tally[t][1] for t in order]
    assert sorted(order) == sorted(t.id for t in TASKS)
    assert rates == sorted(rates) and rates[0] < rates[-1]           # a real spread, failures on top


def test_summary_renders_every_cell_with_its_panel(summary, view):
    html = render_summary(view)
    assert "<html" not in html and "<body" not in html               # a partial, for the dashboard
    for c in summary.cells:
        cid = f"{c.task_id}--{c.condition}"
        btn = re.search(rf'<button class="heat heat-\d"[^>]*data-cell="{cid}"[^>]*>([^<]+)</button>', html)
        assert btn and btn.group(1) == f"{c.passed}/{c.planned}"
        assert html.count(f'<template id="panel-{cid}">') == 1
    assert html.count("<template ") == len(summary.cells)


def test_stat_cards_come_from_the_run(summary, view):
    html = render_report(view)
    assert f'data-count="{100 * summary.passed / summary.planned:.1f}"' in html
    assert (f'data-count="{len(summary.reliable_cells)}" data-decimals="0">{len(summary.reliable_cells)}'
            f'</span><span class="stat-unit">/{len(summary.cells)}</span>') in html
    assert f'>{summary.attempted}</span><span class="stat-unit">/{summary.planned}</span>' in html
    assert "not metered" in html and "no baseline" in html           # unknown stays "—", not a guess
    assert '<span class="chip chip-fail">' in html                   # not every trial passed


def test_a_failed_cell_shows_its_ground_truth_checks_and_trace(summary, view):
    """error_on_checkout places no order, so the side-effect check fails by name, with
    the database's actual-vs-expected detail, next to the steps the agent took."""
    cell = next(c for c in summary.cells
                if (c.task_id, c.condition) == ("buy_blue_shirt", "fault_error_on_checkout"))
    g = next(g for g in cell.grades if g.status == "failed")
    failed = [r for r in g.grade.results if not r.passed]
    assert "exactly_one_new_order" in {r.name for r in failed}

    panel = _panel(render_summary(view), "buy_blue_shirt--fault_error_on_checkout")
    assert f"Checks · trial t{g.trial}" in panel
    for r in failed:
        assert (f'<span class="check-name">{esc(r.name)}</span>'
                f'<span class="check-detail">{esc(r.detail)}</span>') in panel
    assert len(re.findall(r'class="chip chip-\w+">t\d+ ', panel)) == len(cell.grades)  # one verdict chip per trial
    assert panel.count('<li class="step') == len(g.trace["steps"])
    assert esc(g.trace["final"]) in panel                            # the agent's own last word
    assert "replay" not in panel.lower()                             # no placeholder when none was recorded


def test_timeline_marks_perturbed_and_final_steps(view):
    steps = view["cells"]["buy_blue_shirt--fault_expire_session"]["trials"][0]["steps"]
    ol = render_timeline(steps)
    assert ol.startswith('<ol class="timeline">') and ol.endswith("</ol>")
    tones = [m or "ok" for m in re.findall(r'<li class="step(?: step-(perturbed|fail))?(?: step-(?:fault|recovery))?">', ol)]
    assert tones == [s["tone"] for s in steps] and tones[-1] == "fail"
    errors = [s["error"] for s in steps if s.get("error")]
    assert errors and all(f'<p class="step-error">{esc(e)}</p>' in ol for e in errors)
    assert "fill “Email”" in ol and "typed “***”" in ol              # visible label; password masked


def test_cli_rerenders_a_saved_run(summary, seed, tmp_path, capsys):
    trace = tmp_path / "r.trace.jsonl"
    trace.write_text(summary.trace_jsonl())
    naive = _run(seed, tmp_path / "naive", naive_recovery_run_fn())  # a real baseline run
    baseline = naive.passed / naive.planned

    # The scripted hardened agent makes no API calls: its metered cost is exactly $0.
    assert main([str(trace), "--agent", "hardened", "--cost-usd", "0",
                 "--baseline-pass-rate", str(baseline)]) == 0
    html = (tmp_path / "r.html").read_text()                         # default: next to the trace
    assert "hardened · full matrix" in html
    assert f"{100 * (summary.passed / summary.planned - baseline):+.1f} pts" in html
    assert '$<span data-count="0.00"' in html and "not metered" not in html

    out = tmp_path / "sub" / "plain.html"
    assert main([str(trace), "-o", str(out), "--agent", "hardened"]) == 0
    assert "not metered" in out.read_text() and str(out) in capsys.readouterr().out


def test_write_report_keeps_the_eval_call_working(summary, tmp_path):
    out = write_report(summary, tmp_path / "sub" / "r.html", title="Assay — agent eval",
                       subtitle="agent=hardened · conditions=faults · trials=2")
    html = out.read_text()
    assert html.startswith("<!doctype html>") and "<title>Assay — agent eval</title>" in html
    assert "agent=hardened · conditions=faults · trials=2" in html
    assert 'data-cell="buy_blue_shirt--clean"' in html
    # bench.eval.build_run_payload still hands render_report a RunSummary.
    assert 'data-cell="buy_blue_shirt--clean"' in render_report(summary, title="t", subtitle="s")
    named = write_report(summary, tmp_path / "n.html", agent="hardened").read_text()
    assert "hardened · full matrix" in named


def test_timeline_marks_fault_and_recovery_steps():
    steps = [{"action": "click", "url": "/checkout", "target": "text=Place order", "label": "Place order",
              "tone": "ok", "event": "fault", "event_note": "server answered 500 (the order had already committed)"},
             {"action": "goto", "url": "/checkout", "target": "/orders", "tone": "ok",
              "event": "recovery", "event_note": "checked /orders instead of re-ordering"},
             {"action": "goto", "url": "/orders", "target": "/cart", "tone": "ok"}]
    ol = render_timeline(steps)
    assert '<li class="step step-fault">' in ol and '<li class="step step-recovery">' in ol
    assert ol.count('class="step-dot step-mark"') == 2 and ol.count('class="step-note"') == 2
    assert "server answered 500 (the order had already committed)" in ol
    assert "checked /orders instead of re-ordering" in ol
    assert "text=Place order" not in ol                              # redundant selector dropped
