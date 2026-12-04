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
- Space: `--s-1..6` = 4/8/12/16/22/32. Radius: `--r-cell` 7 (heat cells), `--r-btn` 8 (rows, nav items, inputs; half of it on inline `code`), `--r-card` 12, `--r-pill` 999 (chips, buttons, tabs).
- Layout: `--content-max` 1240, `--sidebar-w` 224 (spec: 220–232), `--drawer-w` 400, `--row-h` 40, `--control-h` 32 (buttons, nav items, in-table controls), `--control-h-lg` 36 (inputs, the sign-in button, the tab tray).

### Motion

Smooth, never bouncy. Only transform/opacity animate (the drawer's flex-basis is the one
spec'd exception). Ambient motion (page enter, cross-fade, count-up) reuses
`~/personal-projects/portfolio-simple/design/tokens.css`; interaction timing (hover,
drawer) is short and ease-out, from the Details references (see "Polish pass" below):

| Token | Value | Source | Use |
|---|---|---|---|
| `--ease` | `cubic-bezier(0.7, 0, 0.3, 1)` | portfolio `--ease` | page cross-fade, skeleton shimmer |
| `--ease-out` | `cubic-bezier(0.25, 1, 0.5, 1)` | Stripe's interaction curve | hovers, drawer, swap, enter (starts fast, no overshoot) |
| `--dur-hover` | 160ms | Linear (.16s, its most used) | every hover/state transition |
| `--dur-fade` | 500ms | portfolio `--t-base` | page cross-fade |
| `--dur-drawer` / `--dur-drawer-out` | 300ms / 200ms | Stripe/Dub panels 300ms; Giga closes faster than it opens | drawer open / close, panel blocks |
| `--dur-enter` | 700ms | portfolio `--dur-fade` (fade-ups) | section + row enter |
| `--dur-count` | 1100ms (easeOutQuart) | portfolio `--dur-hero` | count-up |
| `--stagger-section` / `--stagger-row` | 60ms / 50ms | portfolio `--stagger` / `--stagger-grid` | enter; `--stagger-row` also staggers the drawer's blocks |
| `--rise` | 20px | portfolio `--reveal-shift` | enter |
| `--dur-swap`, `--rise-swap` | 140ms, 6px | (none) | drawer content swap |

- **Enter:** `data-enter` on each section fades + rises, staggered by `--stagger-section`; children of a `data-enter-rows` container stagger by `--stagger-row`. Eased with `--ease-out`, so nothing sits invisible waiting for an ease-in. Without JS everything is simply visible.
- **Count-up:** `<span class="stat-value" data-count="73.3" data-decimals="1">73.3</span>`. The final value is in the markup; JS counts 0 → value over `--dur-count`.
- **Drawer:** see the component below. Open: flex-basis 0 → 400px + opacity + translateX(24px → 0) over `--dur-drawer` (300ms); close runs the same in reverse over `--dur-drawer-out` (200ms). Each time a panel fills, its blocks (heading, verdict chips, checks, trace, replay) rise 6px and fade in, `--stagger-row` apart, so the verdict lands first. Switching cells fades the old body out (140ms, 6px rise) before the new blocks stagger in. ✕ or Esc closes and returns focus to the cell.
- **Page to page (dashboard):** `@view-transition { navigation: auto; }` is in tokens.css; `.sidebar` and `.topbar` carry `view-transition-name`s so they hold still while content cross-fades.
- **Reduced motion:** rise, lift and stagger go to 0, drawer (open and close)/enter/swap/count become instant (1ms), count-up is skipped, view transitions are off.

## Components

Each snippet is the canonical markup; states are listed with it.

**Chip** (`bench.ui.chip(kind, text)`): `pass | fail | warn | neutral | accent`. Fully rounded. Status chips (pass/fail/warn/accent) lead with a 6px `currentColor` dot (CSS `::before`, no markup); neutral chips and count badges have none. The text always carries the status, the dot is rhythm, not the signal.
```html
<span class="chip chip-pass">passed</span>  <span class="chip chip-fail">failed</span>
<span class="chip chip-warn">1 skipped</span> <span class="chip">neutral</span>
```

**Inline code** (`<code>`): mono at 0.92em in a hairline chip (`--raised` fill, `--border`, half `--r-btn`), wraps anywhere and keeps its padding across line breaks. Used for commands, headers and keys in running text.

**Button**: pill (`--r-pill`, 16px side padding); primary = light fill, secondary = surface + border; `.btn-icon` is a 32px circle. In-table controls stay 32px; on the sign-in card the button is `--control-h-lg` so it matches the inputs. States: hover (bg/border step up), `:focus-visible` ring, `disabled` / `aria-disabled="true"` (45% opacity, not-allowed), loading = `aria-busy="true"` with the spinner icon (rotates).
```html
<button class="btn btn-primary" type="submit">Sign in</button>
<a class="btn" href="/runs/7">Open report</a>
<button class="btn" aria-busy="true" disabled><svg class="icon">…spinner…</svg>Saving…</button>
<button class="btn btn-icon" aria-label="Close" data-drawer-close>…x icon…</button>
```

**Stat card**: label, mono value (counts up), sub line. Delta classes `.delta-up` / `.delta-down`: inside a stat card they become a tinted pill (`--pass-bg` / `--fail-bg`) so the change reads at a glance; elsewhere (the runs table's Δ column) they stay plain colored text.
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

**Heat cell + matrix**: each cell is a `<button>` showing `p/k`. Hover lifts 2px + brightness 1.25; selected (`aria-pressed="true"`) = 1px `--text` border + 3px ring at 12%. A cell with no trials is a disabled button. Matrix sits in `.matrix-scroll` (overflow-x:auto) inside a card; legend top right. Column headers are variant ids, so they render as ids: `th.variant`, mono 12px `--text-2`, as written (not uppercased), centered over the centered counts. Only the "Task", "Pass" and "Total" headers use `.label`.
```html
<div class="card" data-enter>
  <div class="card-head"><h2>Robustness matrix</h2>
    <div class="legend"><span class="legend-item"><span class="swatch heat-3"></span>3/3</span>…</div></div>
  <div class="card-body matrix-scroll"><table class="matrix">
    <thead><tr><th class="label">Task</th><th class="variant">clean</th>…<th class="label">Pass</th></tr></thead>
    <tbody data-enter-rows><tr><td class="task">cancel_latest_order</td>
      <td><button class="heat heat-0" data-cell="cancel_latest_order--clean" aria-pressed="false"
           aria-label="cancel_latest_order on clean: 0 of 3 passed">0/3</button></td>…
      <td><span class="heat-total">0/21</span></td></tr></tbody>
    <tfoot><tr><td class="label">Total</td><td><span class="heat-total">12/15</span></td>…</tr></tfoot>
  </table></div>
</div>
```

**Drawer** (Stripe-modal feel, right side, 400px; stacks under the matrix below 1000px; at ≥1400px a fixed 480px sheet under the top bar that pushes the stat cards + matrix left, with compact steps and inline checks, so a 15-step trace fits a 1600×880 viewport unscrolled). The Replay section appears only when a replay was recorded. One `<template id="panel-<cell id>">` per cell holds that cell's server-rendered panel; motion.js clones it into the drawer body.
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
    <div class="row">…one chip per trial…</div>
    <section><h3 class="label">Checks · trial t0</h3><ul class="checks">
      <li class="check check-fail">…x…<span class="check-name">latest_cancelled</span>
        <span class="check-detail">scarf order is 'placed' (want 'cancelled')</span></li></ul></section>
    <section><h3 class="label">Trace</h3><ol class="timeline">…steps…</ol></section>
    <section><h3 class="label">Replay</h3><div class="replay-empty">replay not recorded</div></section>
  </template>
</div>
```
Density: head and body pad 16/22px, blocks 16px apart, each section's `.label` sits 8px off its list.

**Timeline step**: 9px dot with a 3px halo, 1px connector. `step` (ok, green), `step step-perturbed` (amber: the action hit an error, i.e. the site didn't behave as expected), `step step-fail` (orange: the step a failed trial ended on). Tone comes from the run view (`steps[].tone`).
```html
<li class="step step-perturbed"><span class="step-dot"></span><div>
  <p class="step-action">click “Void this order”</p><p class="step-meta">/orders/2 · text=Cancel order</p>
  <p class="step-error">no link or button matching 'text=Cancel order'</p></div></li>
```

**Tabs** (segmented pills): links with `aria-current="page"` on the active one (server-rendered, no JS). The tray is a `--surface` pill with a hairline border, sized to its tabs (`width: fit-content`, 36px tall); the active tab is a `--raised` pill with a `--border-strong` hairline, inactive tabs are `--text-2` and brighten on hover.
```html
<nav class="tabs" aria-label="Run sections"><a class="tab" href="?tab=summary" aria-current="page">Summary</a><a class="tab" href="?tab=cases">Cases</a></nav>
```

**App shell, sidebar nav item, top bar**: grid of `.sidebar` (224px) + content; collapses to a top bar under 760px. Nav item states: hover, active (`aria-current="page"`), disabled (`aria-disabled="true"`, for pages that don't exist yet; never a fake count). The icon sits at 70% opacity and comes up to full on hover and on the active item, so the labels lead. Count badge = neutral chip with a mono number, only when the count is real and non-zero (Runs: runs; Review queue: items still waiting for a verdict). Today Runs, Matrix, Review queue and API keys are live; Agents and Settings render disabled.
```html
<div class="shell">
  <nav class="sidebar" aria-label="Main"><a class="brand" href="/">…logo icon…<span>Assay</span><span class="label">acme</span></a>
    <a class="nav-item" href="/" aria-current="page">…runs icon…Runs<span class="chip count mono">7</span></a>
    <a class="nav-item" href="/runs/7?tab=summary">…grid icon…Matrix</a>
    <a class="nav-item" href="/review">…inbox icon…Review queue<span class="chip count mono">3</span></a>
    <a class="nav-item" role="link" aria-disabled="true">…agent icon…Agents</a>
    <a class="nav-item" href="/keys">…key icon…API keys</a>
    <a class="nav-item" role="link" aria-disabled="true">…gear icon…Settings</a>
    <p class="sidebar-foot">Runs on Solari sandboxes · DB-graded</p></nav>
  <div class="shell-content"><header class="topbar"><nav class="crumbs" aria-label="Breadcrumb"><a href="/">Runs</a>…chevron…<span aria-current="page">#7</span></nav><div class="row">…actions…</div></header>
    <main class="main">…</main></div>
</div>
```

**Layout helpers**: `.page` wraps a standalone page (no shell) and centers its `.main`; `.stack` / `.stack-md` stack children vertically with a 4px / 8px gap (e.g. an H1 over its subline).

**Table row**: `.table`, hover bg `--row-hover`, numbers in `.num` (mono, right-aligned). A whole-row link is `<tr class="is-link">` whose first cell holds the `<a>` (it stretches over the row; focus ring on the row). A form inside a row (the Review queue's verdict `<select class="input">` + Resolve button) drops to `--control-h` and 13px so the select and the button line up.

**Empty state** and **skeleton** (loading; shimmer is opacity only):
```html
<div class="empty"><span class="empty-icon">…runs icon…</span><p class="empty-title">No runs yet</p>
  <p class="empty-text">Push a run with <code>bench eval --push-url …</code>.</p></div>
<span class="skel skel-md"></span>   <!-- widths: skel-sm / skel-md / skel-lg -->
```

**Form** (login): `.field` > `<label for>` + `.input` (`--control-h-lg`, 36px); error = `.input[aria-invalid="true"]` + `.form-error` with the alert icon, inline under the field. The submit is a full-width light pill at the same 36px.

**New run form** (`/runs/new`): the same `.field`s, plus `fieldset.field` + `<legend>` for a group (no border; the legend styled like a label) and `.check-grid` of `.check` labels (a checkbox and its mono task id, `accent-color: --text`). Under it, the cost rule in `.muted` and a `.form-error` when the server refuses the run. While a dashboard run is in progress, Runs shows a card (a `warn` chip with the job's status) and the page carries `<meta http-equiv="refresh" content="5">` until the run lands: an HTML refresh, no JS.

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
        fault: name|None, fault_step: i|None, recovery_step: i|None,
        steps: [{action, url, target, label?, value?, error?, tone: ok|perturbed|fail,
                 event?: fault|recovery, event_note?}]}]}}
cells and rows[].cells also carry faults (trials in the cell whose fault fired)
```

Cell ids are `<task>--<variant>` (safe for HTML ids).

Fault/recovery events are inferred only for `fault_*` conditions whose record has
`fault_fired`. Step urls are the page the agent was on, so a 500 shows as the next
step's url being the POST target. Fault (⚡): 500/error/drop faults on the first click
whose next url is `/checkout` (from `/checkout`) or `/orders/N/cancel`; session faults
on the first step after logging in whose next url is `/login`; `slow_load` on the first
`/product/` step. Recovery (✓, passed trials only): the earliest of a retry of the same
label, a visit to `/orders` (or one order), a second "Log in", or for `slow_load` the
next step; failing those, the last step. Load saved results with
`bench.view.load_trials(path)`, or `trials_from_summary(summary)` in-process.

## Polish pass (2026-12, Details references)

A pass over the built system against fixed Details.so references, taking patterns only
(no assets, copy or brand). No color token changed, so the contrast table below still holds.

| Change | Old → new | Reference | Why |
|---|---|---|---|
| `--dur-hover` | 300ms → 160ms | Linear (.16s is its most used duration), Foglamp (.15s), Dub (150ms tabs) | every reference settles hovers in 150–180ms; 300ms read as lag on a dense table |
| `--ease-out` (new) | hovers/drawer/enter used `--ease` (in-out) → `cubic-bezier(0.25, 1, 0.5, 1)` | Stripe's interaction curve (Linear and Giga also ease out) | an ease-in-out spends its first third barely moving; feedback should start at once. `--ease` stays for the page cross-fade and shimmer |
| `--dur-drawer` | 700ms → 300ms | Stripe and Dub panel transitions (300ms) | 700ms held the matrix mid-reflow for most of a second |
| `--dur-drawer-out` (new) | close used `--dur-drawer` → 200ms | Giga (opens 200ms, closes 150ms) | dismissal should be quicker than arrival |
| `--control-h-lg` (new) | `.input` hard-coded 36px → token, shared with the sign-in button and tab tray | Browserbase sign-in CTA | the 32px button sat under 36px inputs; now they line up |
| Buttons | `--r-btn` 8 → `--r-pill`, side padding 12 → 16px | Foglamp (white pill primary, dark pill secondary), Browserbase, Linear, Giga | all four use pill buttons; matches the pill chips |
| Tabs | underline → segmented pills (raised active pill in a hairline tray) | Dub (filled active tab), Foglamp (24h/3d/7d segmented pills) | ties tabs to the pill language; the active state is a shape, not a 2px line |
| Status chips | no dot → 6px leading `currentColor` dot | Foglamp's dot-tagged pill chips | gives verdict chips the same rhythm as status pills in the references |
| Stat delta | colored text → tinted pill inside stat cards | Index (delta as a tinted pill under the value) | the change reads at a glance; tables keep plain colored text |
| Drawer content | whole body rose in at once → blocks stagger (`--stagger-row`), `.label` 8px off its list, block gap 22 → 16px | Linear/Stripe pieces were heroes, so timing came from their site styles; Giga's 4px rise-in for panel content | the verdict lands first; tighter, Linear-like density |
| Inline `code` | bare mono → hairline chip | Twenty (values set in bordered pills) | commands and keys stand out in running text (empty states, API keys page) |
| Sidebar icons | full strength → 70%, full on hover/active | Giga (menu icons a step dimmer than labels) | labels lead; the active item reads brighter |
| Matrix headers | `.label` (uppercase Inter, left) → `th.variant` (mono, as written, centered) | none; DESIGN's own "mono for every id" rule | variant names are ids; uppercasing misspelled them, and left-aligned headers sat off the centered counts |
| In-table `.input` | 36px → 32px, 13px | none; an alignment fix | the Review queue's verdict select now lines up with its Resolve button |

Looked at and kept as built: the heat grid (Relats: rounded cells with even gaps, which
the matrix already has), table rows and hover (Twenty), surface/border steps (Foglamp,
Linear's `#08090a`/`#f7f8f8` sit within a step of ours), stat value size and the login
layout (Browserbase).

## Contrast (WCAG, all ≥ 4.5:1)

text on bg/surface/raised/row-hover 16.7 / 15.7 / 14.7 / 15.4 · text-2 7.5 / 7.1 / 6.6 / 6.9 ·
label 5.8 / 5.4 / 5.1 / 5.3 · pass on pass-bg 11.1 · fail on fail-bg 8.5 · warn on warn-bg 10.7 ·
accent on fail-bg 6.6, on bg 7.6 · fail/warn/pass on surface 9.1 / 12.7 / 12.7 ·
on-primary on text 16.7, on text-2 (hover) 7.5 · heat 3/2/1/0 fg on bg 8.9 / 8.9 / 8.0 / 8.3.
Polish-pass pairs, all from the rows above: stat delta pills = pass on pass-bg 11.1 / fail on
fail-bg 8.5 · active tab and `code` = text on raised 14.7 · `code` in muted text = text-2 on
raised 6.6 · inactive tab and matrix variant headers = text-2 on surface 7.1. The sidebar
icon at 70% (non-text, decorative, beside its label) is 4.2:1 on bg, above the 3:1 non-text bar.
