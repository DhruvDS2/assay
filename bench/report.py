"""
B1: the report, a static, self-contained HTML page of one matrix run.

This is the sales-proof. It renders the run view (`bench.view.run_view`) on the
design system (DESIGN.md: design/tokens.css + design/motion.js, inlined so the file
opens offline and can be emailed as-is):

  * **Header:** agent, pass/fail status, the matrix shape.
  * **Stat cards:** pass rate (passed/planned, delta vs a baseline when one is
    known), pass^k reliable cells, cases run, API cost ("—" when not metered).
  * **Robustness matrix:** task x variant heat cells, **worst rows first** (a green
    wall hides nothing; the broken rows are what a buyer needs to see).
  * **Failure drawer:** per cell, every trial's verdict, the named ground-truth
    checks with their actual-vs-expected detail ("0 new orders created (want
    exactly 1)", the database's own account, not a guess about a screenshot), the
    agent's step trace and its final message.

Every number comes from the run view; unknown values render as "—", never a guess.
`render_summary` is the shared partial the dashboard embeds; `render_timeline` is the
step trace it reuses on its Trace tab.

    python -m bench.report runs/r.trace.jsonl -o runs/r.html --agent hardened
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from bench.ui import chip, document, esc, heat_level, icon
from bench.view import load_trials, run_view, trials_from_summary

if TYPE_CHECKING:
    from bench.run import RunSummary

_UNNAMED = "unnamed agent"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _cents(usd: float) -> int:
    """Decimals for a dollar amount: cents for $1+, finer below so a real $0.004 isn't shown as 0.00."""
    return 2 if usd == 0 or usd >= 1 else 4


def _count(value: float, decimals: int = 0) -> str:
    """A number motion.js counts up to; the final value is already in the markup."""
    return f'<span data-count="{value:.{decimals}f}" data-decimals="{decimals}">{value:.{decimals}f}</span>'


# ------------------------------------------------------------------ stat cards


def _stat(label: str, value: str, sub: str) -> str:
    return (f'<div class="card stat" data-enter><span class="label">{esc(label)}</span>'
            f'<span class="stat-value">{value}</span><span class="stat-sub">{sub}</span></div>')


def _stats(view: dict) -> str:
    t, k = view["totals"], view["trials_per_cell"]
    pp = f'<span class="mono">{t["passed"]}/{t["planned"]}</span> passed'

    rate = _count(100 * t["pass_rate"], 1) + '<span class="stat-unit">%</span>'
    if view["delta"] is None:
        rate_sub = f"{pp} · no baseline"
    else:
        pts = 100 * view["delta"]
        cls = "delta-up mono" if pts > 0 else "delta-down mono" if pts < 0 else "mono"
        rate_sub = f'{pp} · <span class="stat-delta"><span class="{cls}">{pts:+.1f} pts</span> vs baseline</span>'

    reliable = _count(t["reliable_cells"]) + f'<span class="stat-unit">/{t["cells"]}</span>'
    reliable_sub = f"cells where all {k} trials passed" if k != 1 else "cells whose trial passed"

    cases = _count(t["attempted"]) + f'<span class="stat-unit">/{t["planned"]}</span>'
    cases_sub = f'<span class="mono">{t["skipped"]}</span> skipped'

    cost = view["cost"]
    if cost is None:
        spend, spend_sub = "—", "not metered"
    else:
        usd, per = cost["usd"], cost["per_case"]
        spend = "$" + _count(usd, _cents(usd))
        spend_sub = ("— per case (nothing attempted)" if per is None
                     else f'<span class="mono">${per:.{_cents(per)}f}</span> per case')

    return ('<div class="stats">'
            + _stat("Pass rate", rate, rate_sub)
            + _stat(f"pass^{k}", reliable, reliable_sub)
            + _stat("Cases run", cases, cases_sub)
            + _stat("API cost", spend, spend_sub)
            + "</div>")


# ------------------------------------------------------------------ matrix


def _legend(k: int) -> str:
    """One swatch per heat band that k trials can land in, labelled with its counts."""
    items = []
    for band in (3, 2, 1, 0):
        ps = [p for p in range(k, -1, -1) if heat_level(p, k) == band]
        if not ps:
            continue
        counts = f"{ps[0]}/{k}" if len(ps) == 1 else f"{ps[-1]}–{ps[0]}/{k}"
        items.append(f'<span class="legend-item"><span class="swatch heat-{band}"></span>{counts}</span>')
    return f'<div class="legend"><span class="sr-only">Legend, trials passed per cell:</span>{"".join(items)}</div>'


def _heat_cell(c: dict) -> str:
    where = f"{c['task']} on {c['variant']}"
    if not c["planned"]:
        return (f'<button class="heat heat-0" type="button" data-cell="{esc(c["id"])}" disabled '
                f'aria-label="{esc(where)}: not run">—</button>')
    label = f"{where}: {c['passed']} of {c['planned']} passed"
    if c["skipped"]:
        label += f", {c['skipped']} skipped"
    fault = ' data-fault' if c.get("faults") else ""    # tokens.css draws a small bolt glyph
    return (f'<button class="heat heat-{heat_level(c["passed"], c["planned"])}" type="button" '
            f'data-cell="{esc(c["id"])}"{fault} aria-pressed="false" aria-label="{esc(label)}">'
            f'{c["passed"]}/{c["planned"]}</button>')


def _total(x: dict) -> str:
    return f'<td><span class="heat-total">{x["passed"]}/{x["planned"]}</span></td>'


def _matrix(view: dict) -> str:
    # <wbr> after each "_": a long variant name may wrap there when the drawer narrows the matrix.
    head = "".join(f'<th class="variant" scope="col" title="{esc(v["description"])}">'
                   f'{esc(v["name"]).replace("_", "_<wbr>")}</th>'
                   for v in view["variants"])
    rows = "".join(
        f'<tr><th class="task" scope="row">{esc(r["task"])}</th>'
        + "".join(f"<td>{_heat_cell(c)}</td>" for c in r["cells"])
        + _total(r) + "</tr>"
        for r in view["rows"]
    )
    foot = "".join(_total(v) for v in view["variant_totals"]) + _total(view["totals"])
    return (
        '<div class="card" data-enter>'
        '<div class="card-head"><div><h2>Robustness matrix</h2>'
        '<p class="muted">Worst rows first. Select a cell for its checks and trace.</p></div>'
        f'{_legend(view["trials_per_cell"])}</div>'
        '<div class="card-body matrix-scroll"><table class="matrix">'
        f'<thead><tr><th class="label" scope="col">Task</th>{head}<th class="label" scope="col">Pass</th></tr></thead>'
        f"<tbody data-enter-rows>{rows}</tbody>"
        f'<tfoot><tr><th class="label" scope="row">Total</th>{foot}</tr></tfoot>'
        "</table></div></div>"
    )


# ------------------------------------------------------------------ drawer


_EVENTS = {"fault": ("bolt", "Fault"), "recovery": ("check", "Recovered")}


def render_timeline(steps: list[dict]) -> str:
    """The <ol class="timeline"> for one trial's steps (tones and fault/recovery events
    come from the run view). An event step swaps its dot for an icon marker and adds
    its note on a tinted line: warn for the fault, pass for the recovery."""
    items = []
    for s in steps:
        tone = s.get("tone", "ok")
        event = s.get("event") if s.get("event") in _EVENTS else None
        target, label = s.get("target", ""), s.get("label")
        action = f"{s['action']} “{label}”" if label else f"{s['action']} {target}".strip()
        # the target adds nothing when it is just the label as a text selector
        shown = label and target and target != f"text={label}"
        meta = s.get("url", "") + (f" · {target}" if shown else "")
        lines = [f'<p class="step-action">{esc(action)}</p>', f'<p class="step-meta">{esc(meta)}</p>']
        if "value" in s:
            lines.append(f'<p class="step-meta">typed “{esc(s["value"])}”</p>')
        if s.get("error"):
            lines.append(f'<p class="step-error">{esc(s["error"])}</p>')
        dot = '<span class="step-dot"></span>'
        if event:
            name, said = _EVENTS[event]
            lines.append(f'<p class="step-note">{icon(name)}<span class="sr-only">{said}: </span>'
                         f'{esc(s.get("event_note", ""))}</p>')
            dot = f'<span class="step-dot step-mark">{icon(name)}</span>'
        if tone == "fail":
            lines.append('<span class="sr-only">the failed trial ended on this step</span>')
        cls = "step" if tone == "ok" else f"step step-{tone}"
        if event:
            cls += f" step-{event}"
        items.append(f'<li class="{cls}">{dot}<div>{"".join(lines)}</div></li>')
    return f'<ol class="timeline">{"".join(items)}</ol>'


_TRIAL_CHIP = {"passed": "pass", "failed": "fail", "skipped": "warn"}


def _checks(trial: dict) -> str:
    if not trial["checks"]:
        why = "skipped: infra never let the agent run" if trial["status"] == "skipped" else "no grade recorded"
        return f'<p class="muted">No checks ran ({why}).</p>'
    items = []
    for c in trial["checks"]:
        if c["passed"]:
            items.append(f'<li class="check check-pass">{icon("check", "passed")}'
                         f'<span class="check-name">{esc(c["name"])}</span></li>')
        else:
            items.append(f'<li class="check check-fail">{icon("x", "failed")}'
                         f'<span class="check-name">{esc(c["name"])}</span>'
                         f'<span class="check-detail">{esc(c["detail"])}</span></li>')
    return f'<ul class="checks">{"".join(items)}</ul>'


def _panel(cell: dict) -> str:
    """One <template> per cell; motion.js clones it into the drawer body."""
    where = " · ".join(x for x in (cell["variant"], cell["description"],
                                   f'{cell["passed"]}/{cell["planned"]} passed') if x)
    head = f'<div><p class="mono">{esc(cell["task"])}</p><p class="muted">{esc(where)}</p></div>'
    trials = cell["trials"]
    if not trials:
        return (f'<template id="panel-{esc(cell["id"])}">{head}'
                '<p class="muted">No trials ran in this cell.</p></template>')
    chips = "".join(chip(_TRIAL_CHIP.get(t["status"], "neutral"), f"t{t['trial']} {t['status']}")
                     for t in trials)
    focus = next((t for t in trials if t["status"] == "failed"), trials[-1])
    if focus.get("fault") and focus.get("fault_fired"):
        chips += _event_chip("warn", "bolt", focus["fault"].replace("_", " "))
    if focus.get("recovery_step") is not None:
        chips += _event_chip("pass", "check", "recovered")
    trace = render_timeline(focus["steps"]) if focus["steps"] else '<p class="muted">No steps recorded.</p>'
    if focus["final"]:
        trace += f'<p class="step-meta step-final">final message: “{esc(focus["final"])}”</p>'
    replay = (f'<section><h3 class="label">Replay</h3><a class="btn" href="{esc(focus["replay"])}" '
              f'target="_blank" rel="noopener">{icon("play")}Open replay</a></section>'
              if focus.get("replay") else "")              # no placeholder when none was recorded
    return (
        f'<template id="panel-{esc(cell["id"])}">{head}<div class="row">{chips}</div>'
        f'<section><h3 class="label">Checks · trial t{focus["trial"]}</h3>{_checks(focus)}</section>'
        f'<section><h3 class="label">Trace</h3>{trace}</section>{replay}</template>'
    )


def _event_chip(kind: str, glyph: str, text: str) -> str:
    """A verdict chip led by an icon (the fault bolt, the recovery check) instead of a dot."""
    return f'<span class="chip chip-{kind} chip-event">{icon(glyph)}{esc(text)}</span>'


def _drawer(view: dict) -> str:
    return (
        '<div class="drawer-host" data-drawer-host>'
        f'<div class="drawer-main">{_matrix(view)}</div>'
        '<aside class="drawer card" data-drawer hidden inert aria-label="Cell details">'
        '<div class="drawer-panel"><div class="drawer-head"><span class="label">Cell detail</span>'
        f'<button class="btn btn-icon" type="button" data-drawer-close aria-label="Close drawer">{icon("x")}</button></div>'
        '<div class="drawer-body" data-drawer-body aria-live="polite"></div></div></aside>'
        + "".join(_panel(view["cells"][c["id"]]) for r in view["rows"] for c in r["cells"])
        + "</div>"
    )


# ------------------------------------------------------------------ public API


def render_summary(view: dict) -> str:
    """The shared partial: stat cards + robustness matrix + failure drawer (no <html>)."""
    if not view["rows"]:
        return (f'<div class="card empty" data-enter><span class="empty-icon">{icon("grid")}</span>'
                '<p class="empty-title">No trial results</p>'
                '<p class="empty-text">This run recorded no trials, so there is nothing to grade.</p></div>')
    return _stats(view) + _drawer(view)


def _status(t: dict) -> str:
    if not t["planned"]:
        status = chip("neutral", "no trials")
    elif t["passed"] == t["planned"]:
        status = chip("pass", f"all {t['planned']} passed")
    else:
        failed = t["attempted"] - t["passed"]
        status = chip("fail", f"{failed} failed" if failed else "incomplete")
    return status + (" " + chip("warn", f"{t['skipped']} skipped") if t["skipped"] else "")


def render_report(view: "dict | RunSummary", *, title: Optional[str] = None,
                  subtitle: Optional[str] = None, prelude: str = "") -> str:
    """
    The full self-contained page (tokens.css + motion.js inlined, no external
    requests). `view` is a run view; a RunSummary is also accepted so the existing
    `bench.eval.build_run_payload` call keeps working (its agent name is unknown).
    """
    if not isinstance(view, dict):
        view = run_view(trials_from_summary(view), agent="")
    agent = view["agent"] or _UNNAMED
    shape = (f'{_plural(len(view["tasks"]), "task")} × {_plural(len(view["variants"]), "variant")} × '
             f'{_plural(view["trials_per_cell"], "trial")} · graded by reading the shop database')
    body = (
        '<div class="page"><header class="topbar"><nav class="crumbs" aria-label="Breadcrumb"><span>Runs</span>'
        f'{icon("chevron")}<span aria-current="page">{esc(agent)}</span></nav>'
        f'<div>{_status(view["totals"])}</div></header>'
        '<main class="main">'
        f'<div class="stack" data-enter><h1>{esc(agent)} · full matrix</h1><p class="muted">{esc(shape)}</p>'
        + (f'<p class="muted">{esc(subtitle)}</p>' if subtitle else "")
        + f"</div>{prelude}{render_summary(view)}</main></div>"
    )
    return document(title or f"{agent} · full matrix · Assay", body, assets="inline")


def write_report(
    summary,
    path: str | Path,
    *,
    title: Optional[str] = None,
    subtitle: Optional[str] = None,
    agent: Optional[str] = None,
    cost_usd: Optional[float] = None,
    baseline_pass_rate: Optional[float] = None,
    prelude: str = "",
) -> Path:
    """Render an in-memory RunSummary to `path`. Cost and baseline only when actually known.
    `prelude` is markup placed above the matrix (e.g. bench.compare.render_comparison)."""
    view = run_view(trials_from_summary(summary), agent=agent or "",
                    cost_usd=cost_usd, baseline_pass_rate=baseline_pass_rate)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_report(view, title=title, subtitle=subtitle, prelude=prelude),
                    encoding="utf-8")
    return path


# ----------------------------------------------------------------------- CLI
# Re-render a report from saved run results (the <report>.trace.jsonl the eval
# writes), e.g. to add a cost or baseline after the fact. No run happens here.


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m bench.report",
                                description="Render the HTML report from a saved <run>.trace.jsonl.")
    p.add_argument("trace", type=Path, help="per-trial results written by `bench eval --report`")
    p.add_argument("-o", "--out", type=Path, default=None,
                   help="output HTML (default: next to the trace, <run>.html)")
    p.add_argument("--agent", required=True, help="agent name shown in the header")
    p.add_argument("--cost-usd", type=float, default=None,
                   help="metered API spend for the run in USD (omit when not metered)")
    p.add_argument("--baseline-pass-rate", type=float, default=None,
                   help="baseline pass rate as a fraction 0..1, for the delta (omit when none)")
    args = p.parse_args(argv)
    if args.baseline_pass_rate is not None and not 0 <= args.baseline_pass_rate <= 1:
        p.error("--baseline-pass-rate is a fraction between 0 and 1")
    if args.cost_usd is not None and args.cost_usd < 0:
        p.error("--cost-usd cannot be negative")

    name = args.trace.name
    stem = name.removesuffix(".trace.jsonl") if name.endswith(".trace.jsonl") else args.trace.stem
    out = args.out or args.trace.with_name(stem + ".html")
    view = run_view(load_trials(args.trace), agent=args.agent,
                    cost_usd=args.cost_usd, baseline_pass_rate=args.baseline_pass_rate)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_report(view), encoding="utf-8")
    print(f"wrote {out}  ({out.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
