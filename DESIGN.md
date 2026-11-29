# Assay design system

The report (`bench/report.py`) and the dashboard (`bench/tenancy.py`) are built from
three files and nothing else:

- `design/tokens.css`: every color, size, radius, duration, plus the component classes below
- `design/motion.js`: enter stagger, count-up, failure drawer (vanilla, no deps, ~150 lines)
- `bench/ui.py` + `bench/view.py`: the Python side (page wrapper, icons, chips; the run-view data shape)

**Rules.** No hard-coded colors, sizes or durations outside `tokens.css`: use the
custom properties and classes. Real `<button>` / `<a>` / `<label>` elements. Visible
`:focus-visible` rings (already global). Text contrast ≥ 4.5:1 (table below). Inline
stroke SVG icons from `bench.ui.icon`, never emoji, never an icon library. No frontend
framework, no new dependencies.

**Out of scope, never restyled:** the shop (`app/templates`, its CSS, the site
variants). Graders and variants match its exact HTML, and its CSS lands in the agent's
page text. Also the auto API docs (`/docs`) and terminal output.

## Tokens

### Color

| Token | Value | Use |
|---|---|---|
| `--bg` | `#0B0C0E` | page |
| `--surface` | `#121418` | cards, drawer |
| `--raised` | `#181B20` | active nav item, skeletons, neutral chip |
| `--border` / `--border-strong` | `#1E2127` / `#262A31` | hairlines / inputs, timeline connector |
| `--row-hover` | `#14171B` | table row + nav hover |
| `--text` / `--text-2` / `--label` | `#ECEDEF` / `#9BA1A9` / `#868C94` | primary / secondary / labels. **No grey dimmer than `--label` on text** |
| `--pass` on `--pass-bg` | `#7EEBB8` on `#10251B` | pass chip, ✓, ok timeline dot |
| `--fail` on `--fail-bg` | `#FF9E6E` on `#2A1610` | fail chip, ✕, actual-vs-expected line |
| `--warn` on `--warn-bg` | `#F5D46A` on `#2A2410` | warn chip, perturbed timeline dot. `--warn-bg` is derived (not in the spec): same lightness as the pass/fail bgs |
| `--accent` | `#FF7A3D` | fail emphasis only, **at most one element per screen** (e.g. the worst cell's marker or a failing gate chip) |
| `--on-primary` | `#0B0C0E` | text on the light primary button |

Heat cells (bg / text / border). **Always print the count in the cell, never color alone.**

| Band | Class | bg | text | border |
|---|---|---|---|---|
| 3/3 | `.heat-3` | `#163826` | `#7EEBB8` | `#1F4A33` |
| 2/3 | `.heat-2` | `#3A3110` | `#F5D46A` | `#4A3D12` |
| 1/3 | `.heat-1` | `#46210F` | `#FFB089` | `#5A2A16` |
| 0/3 | `.heat-0` | `#5C1D12` | `#FFC2AE` | `#7A2416` |

For k ≠ 3 trials, `bench.ui.heat_level(passed, planned)` maps to the same four bands
(3 only when every trial passed).

### Type, space, radius

- UI: Inter 400/500/600 (`--font-ui`). **JetBrains Mono (`--font-mono`, class `.mono`) for every number, id, task name, check name and cost.** Fonts are referenced by name with system fallbacks; no web font is downloaded (the report must work offline).
- H1 26px/600, tracking -0.02em. Body 14px. Small 13px. Labels 11–12px uppercase, tracking .06em (`.label`, `.label-lg`). Stat value 30px mono.
- Space: `--s-1..6` = 4/8/12/16/22/32. Radius: `--r-cell` 7 (heat cells), `--r-btn` 8 (buttons, rows, nav items), `--r-card` 12, `--r-pill` 999 (chips).
- Layout: `--content-max` 1240, `--sidebar-w` 224 (spec: 220–232), `--drawer-w` 400, `--row-h` 40, `--control-h` 32.

### Motion

Smooth, never bouncy. Only transform/opacity animate (the drawer's flex-basis is the one
spec'd exception). Values reuse `~/personal-projects/portfolio-simple/design/tokens.css`
where it has a counterpart:

| Token | Value | Portfolio source | Spec value it replaces |
|---|---|---|---|
| `--ease` | `cubic-bezier(0.7, 0, 0.3, 1)` | `--ease` | `cubic-bezier(.22,1,.36,1)` |
| `--dur-hover` | 300ms | `--dur-fast` (hovers) | 180ms |
| `--dur-fade` | 500ms | `--t-base` | 250ms |
| `--dur-drawer` | 700ms | `--dur-expand` (card → panel) | 550ms |
| `--dur-enter` | 700ms | `--dur-fade` (fade-ups) | 700ms |
| `--dur-count` | 1100ms (easeOutQuart) | `--dur-hero` | 1100ms |
| `--stagger-section` / `--stagger-row` | 60ms / 50ms | `--stagger` / `--stagger-grid` | 40–60ms |
| `--rise` | 20px | `--reveal-shift` | 10px |
| `--dur-swap`, `--rise-swap` | 140ms, 6px | (none) | spec |

- **Enter:** `data-enter` on each section fades + rises, staggered by `--stagger-section`; children of a `data-enter-rows` container stagger by `--stagger-row`. Without JS everything is simply visible.
- **Count-up:** `<span class="stat-value" data-count="73.3" data-decimals="1">73.3</span>`. The final value is in the markup; JS counts 0 → value over `--dur-count`.
- **Drawer:** see the component below. Open: flex-basis 0 → 400px + opacity + translateX(24px → 0) over `--dur-drawer`. Switching cells cross-fades the body (out 140ms with a 6px rise, then in). ✕ or Esc closes and returns focus to the cell.
- **Page to page (dashboard):** `@view-transition { navigation: auto; }` is in tokens.css; `.sidebar` and `.topbar` carry `view-transition-name`s so they hold still while content cross-fades.
- **Reduced motion:** rise, lift and stagger go to 0, drawer/enter/swap/count become instant (1ms), count-up is skipped, view transitions are off.

## Components

Each snippet is the canonical markup; states are listed with it.

**Chip** (`bench.ui.chip(kind, text)`): `pass | fail | warn | neutral | accent`.
```html
<span class="chip chip-pass">passed</span>  <span class="chip chip-fail">failed</span>
<span class="chip chip-warn">1 skipped</span> <span class="chip">neutral</span>
```

**Button**: primary = light fill, secondary = surface + border. States: hover (bg/border step up), `:focus-visible` ring, `disabled` / `aria-disabled="true"` (45% opacity, not-allowed), loading = `aria-busy="true"` with the spinner icon (rotates).
```html
<button class="btn btn-primary" type="submit">Sign in</button>
<a class="btn" href="/runs/7">Open report</a>
<button class="btn" aria-busy="true" disabled><svg class="icon">…spinner…</svg>Saving…</button>
<button class="btn btn-icon" aria-label="Close" data-drawer-close>…x icon…</button>
```

**Stat card**: label, mono value (counts up), sub line. Delta classes `.delta-up` / `.delta-down`.
```html
<div class="stats">
  <div class="card stat" data-enter>
    <span class="label">Pass rate</span>
    <span class="stat-value"><span data-count="73.3" data-decimals="1">73.3</span><span class="stat-unit">%</span></span>
    <span class="stat-sub"><span class="delta-up mono">+4.8 pts</span> vs baseline</span>
  </div>
</div>
```
Empty value (unknown, e.g. cost not metered): render `—` with sub "not metered". Never a placeholder number.

**Heat cell + matrix**: each cell is a `<button>` showing `p/k`. Hover lifts 2px + brightness 1.25; selected (`aria-pressed="true"`) = 1px `--text` border + 3px ring at 12%. A cell with no trials is a disabled button. Matrix sits in `.matrix-scroll` (overflow-x:auto) inside a card; legend top right.
```html
<div class="card" data-enter>
  <div class="card-head"><h2>Robustness matrix</h2>
    <div class="legend"><span class="legend-item"><span class="swatch heat-3"></span>3/3</span>…</div></div>
  <div class="card-body matrix-scroll"><table class="matrix">
    <thead><tr><th class="label">Task</th><th class="label">clean</th>…<th class="label">Pass</th></tr></thead>
    <tbody data-enter-rows><tr><td class="task">cancel_latest_order</td>
      <td><button class="heat heat-0" data-cell="cancel_latest_order--clean" aria-pressed="false"
           aria-label="cancel_latest_order on clean: 0 of 3 passed">0/3</button></td>…
      <td><span class="heat-total">0/21</span></td></tr></tbody>
    <tfoot><tr><td class="label">Total</td><td><span class="heat-total">12/15</span></td>…</tr></tfoot>
  </table></div>
</div>
```

**Drawer** (Stripe-modal feel, right side, 400px; stacks under the matrix below 1000px). One `<template id="panel-<cell id>">` per cell holds that cell's server-rendered panel; motion.js clones it into the drawer body.
```html
<div class="drawer-host" data-drawer-host>
  <div class="drawer-main">…matrix card…</div>
  <aside class="drawer card" data-drawer hidden inert aria-label="Cell details">
    <div class="drawer-panel">
      <div class="drawer-head"><span class="label">Cell detail</span>
        <button class="btn btn-icon" data-drawer-close aria-label="Close drawer">…x…</button></div>
      <div class="drawer-body" data-drawer-body aria-live="polite"></div>
    </div>
  </aside>
  <template id="panel-cancel_latest_order--clean">
    <div><p class="mono">cancel_latest_order</p><p class="muted">clean · the unmodified shop · 0/3 passed</p></div>
    <div>…one chip per trial…</div>
    <section><h3 class="label">Checks · trial t0</h3><ul class="checks">
      <li class="check check-fail">…x…<span class="check-name">latest_cancelled</span>
        <span class="check-detail">scarf order is 'placed' (want 'cancelled')</span></li></ul></section>
    <section><h3 class="label">Trace</h3><ol class="timeline">…steps…</ol></section>
    <section><h3 class="label">Replay</h3><div class="replay-empty">replay not recorded</div></section>
  </template>
</div>
```

**Timeline step**: 9px dot with a 3px halo, 1px connector. `step` (ok, green), `step step-perturbed` (amber: the action hit an error, i.e. the site didn't behave as expected), `step step-fail` (orange: the step a failed trial ended on). Tone comes from the run view (`steps[].tone`).
```html
<li class="step step-perturbed"><span class="step-dot"></span><div>
  <p class="step-action">click “Void this order”</p><p class="step-meta">/orders/2 · text=Cancel order</p>
  <p class="step-error">no link or button matching 'text=Cancel order'</p></div></li>
```

**Tabs** (underline): links with `aria-current="page"` on the active one (server-rendered, no JS).
```html
<nav class="tabs" aria-label="Run sections"><a class="tab" href="?tab=summary" aria-current="page">Summary</a><a class="tab" href="?tab=cases">Cases</a></nav>
```

**App shell, sidebar nav item, top bar**: grid of `.sidebar` (224px) + content; collapses to a top bar under 760px. Nav item states: hover, active (`aria-current="page"`), disabled (`aria-disabled="true"`, for pages that don't exist yet; never a fake count). Count badge = neutral chip with a mono number, only when the count is real.
```html
<div class="shell">
  <aside class="sidebar"><a class="brand" href="/">…logo icon…<span>Assay</span><span class="label">acme</span></a>
    <a class="nav-item" href="/" aria-current="page">…runs icon…Runs</a>
    <span class="nav-item" aria-disabled="true">…key icon…API keys</span>
    <p class="sidebar-foot">Runs on Solari sandboxes · DB-graded</p></aside>
  <div><header class="topbar"><nav class="crumbs" aria-label="Breadcrumb"><a href="/">Runs</a>…chevron…<span aria-current="page">#7</span></nav><div>…actions…</div></header>
    <main class="main">…</main></div>
</div>
```

**Layout helpers**: `.page` wraps a standalone page (no shell) and centers its `.main`; `.stack` / `.stack-md` stack children vertically with a 4px / 8px gap (e.g. an H1 over its subline).

**Table row**: `.table`, hover bg `--row-hover`, numbers in `.num` (mono, right-aligned). A whole-row link is `<tr class="is-link">` whose first cell holds the `<a>` (it stretches over the row; focus ring on the row).

**Empty state** and **skeleton** (loading; shimmer is opacity only):
```html
<div class="empty"><span class="empty-icon">…runs icon…</span><p class="empty-title">No runs yet</p>
  <p class="empty-text">Push a run with <code>bench eval --push-url …</code>.</p></div>
<span class="skel skel-md"></span>   <!-- widths: skel-sm / skel-md / skel-lg -->
```

**Form** (login): `.field` > `<label for>` + `.input`; error = `.input[aria-invalid="true"]` + `.form-error` with the alert icon, inline under the field.

## Python side

- `bench.ui.document(title, body, assets="inline"|"linked")`: the full page. `inline` embeds tokens.css + motion.js (self-contained report); `linked` points at `/design/tokens.css` and `/design/motion.js` (the dashboard serves the `design/` directory there).
- `bench.ui.icon(name, label="")`: names: check, x, chevron, runs, grid, inbox, agent, key, gear, alert, play, spinner, logo.
- `bench.ui.chip(kind, text)`, `bench.ui.heat_level(passed, planned)`, `bench.ui.esc(value)`.

### Run view (`bench.view`)

Run results are the per-trial JSON lines the eval writes next to the report
(`<report>.trace.jsonl`, from `RunSummary.trace_jsonl()`): `{task, condition, trial,
status, checks: [[name, passed, detail]], steps: [...], final}` plus optional
`fault_fired` and `replay`. `run_view(trials, *, agent, cost_usd=None,
baseline_pass_rate=None)` turns them into the one dict both UIs render:

```text
agent, trials_per_cell, baseline_pass_rate, delta (pass-rate difference or None)
tasks: [task ids, worst first]
variants: [{name, description}]
totals: {passed, planned, attempted, skipped, pass_rate (passed/planned),
         pass_rate_attempted, reliable_cells (cells with every trial passed), cells}
cost: {usd, per_case} | None            (None = not metered: show "—", never a guess)
rows: [{task, passed, planned, attempted, skipped,
        cells: [{id, task, variant, passed, planned, attempted, skipped}]}]   (worst first)
variant_totals: [{variant, passed, planned, attempted, skipped}]
cells: {id: {...cell, description, trials: [{trial, status, fault_fired, final, replay,
        checks: [{name, passed, detail}],
        steps: [{action, url, target, label?, value?, error?, tone: ok|perturbed|fail}]}]}}
```

Cell ids are `<task>--<variant>` (safe for HTML ids). Load saved results with
`bench.view.load_trials(path)`, or `trials_from_summary(summary)` in-process.

## Contrast (WCAG, all ≥ 4.5:1)

text on bg/surface/raised/row-hover 16.7 / 15.7 / 14.7 / 15.4 · text-2 7.5 / 7.1 / 6.6 / 6.9 ·
label 5.8 / 5.4 / 5.1 / 5.3 · pass on pass-bg 11.1 · fail on fail-bg 8.5 · warn on warn-bg 10.7 ·
accent on fail-bg 6.6, on bg 7.6 · fail/warn/pass on surface 9.1 / 12.7 / 12.7 ·
on-primary on text 16.7, on text-2 (hover) 7.5 · heat 3/2/1/0 fg on bg 8.9 / 8.9 / 8.0 / 8.3.
