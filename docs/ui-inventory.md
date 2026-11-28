# UI inventory

A read-only sweep of every surface in this repo that renders something a person looks at, done to
prepare for a redesign. It reflects commit `8f12c2c`. I found the surfaces by grepping for
`HTMLResponse`, `TemplateResponse`, `<html`, `<table`, `<style`, `.html` and `print(` across `app/`,
`bench/`, `tests/`, the Action and CI. Then I read the code for each one, and ran a few in-process
`TestClient` calls to confirm what the error pages and docs routes actually return. This doc
describes the current state and does not propose a design direction.

## Summary

| # | Surface | File(s) | Rendering approach | Main components |
|---|---|---|---|---|
| 1 | Shop pages | `app/templates/*.html`, `app/main.py` | Jinja2 with `extends "base.html"`; one inline `<style>` in `base.html`; no JS (a hard rule) | top nav, data tables, POST forms, browser-default buttons, totals |
| 2 | Shop error responses | `app/templates/error.html`, `app/main.py::_error_page`, FastAPI defaults | three formats: Jinja HTML, plain text, JSON | heading + message + back link |
| 3 | Mutated shop ("condition viewer") | `app/mutations.py`, `app/main.py::default_app` (`GT_MUTATIONS`) | middleware that rewrites outgoing HTML with regex and string replaces; inline `style=` attrs | sale banner, cookie notice, decoy CTA, "Deals" link, `<details>` menu |
| 4 | Fault responses | `app/faults.py` (`GT_FAULTS`) | `PlainTextResponse` 500s, or a redirect to `/login` | none (bare text) |
| 5 | B1 robustness report | `bench/report.py::render_report` / `write_report` | one f-string page; inline `_CSS` with `:root` tokens; no JS, no external assets | stat cards, flat "matrix" table, status badges, `<details>` failure traces, grader table, footer |
| 6 | Tenant login + run list | `bench/tenancy.py::_page`, `_login_html`, `_dashboard_html` | f-strings; a separate minified inline `<style>`; no JS | login form, runs table, sign-out button, empty state |
| 7 | Run detail | `bench/tenancy.py::run_report` (`/runs/{id}`) | serves the stored B1 HTML verbatim; `_page` fallback and 404 | the whole B1 report, or a 3-line fallback |
| 8 | Auto API docs | `bench/tenancy.py::create_control_app` (`FastAPI()` defaults) | FastAPI Swagger UI at `/docs` and ReDoc at `/redoc`; JS from a CDN | API explorer |
| 9 | Terminal output | `bench/run.py`, `eval.py`, `gradecompare.py`, `selfcheck.py`, `customer.py`, `hardened.py`, `a2_measure.py`, `solari.py`, `__main__.py`, `tenancy.py::main` | fixed-width `print` tables | ASCII tables, `GATE: PASS/FAIL` line |
| 10 | CI surface | `.github/workflows/ci.yml`, `action.yml` | job log, plus `runs/report.html` uploaded as the `assay-report` artifact (ci.yml only) | log lines, artifact zip |

**Checked and found not to render anything:** `bench/review_queue.py` (a pure data structure with
no view). `bench/graders.py::LlmScreenshotGrader` (it judges `visible_text`, and no image is ever
rendered). `bench/sitegraph.py`, `bench/agent.py` and `bench/receipt_grader.py` (they parse the
shop's HTML but don't produce any). `bench/solari.py` (serves the same shop in a VM; its replays
are hosted by Solari, not rendered by Assay). The README's 4 mermaid diagrams are documentation
only.

---

## 1. Shop pages

- **Files and routes** (`app/main.py`). Every page goes through `render()` (lines 63-75), which
  injects `user` and `cart_count`.
  - `GET /login` → `login.html`. A failed `POST /login` re-renders it with a 401 and an error.
  - `GET /` → `products.html`
  - `GET /product/{sku}` → `product.html`
  - `GET /cart` → `cart.html`
  - `GET /checkout` → `checkout.html` (redirects to `/cart` if the cart is empty)
  - `GET /orders` → `orders.html`
  - `GET /orders/{id}` → `order.html`
  - Every `POST` (`/cart/add`, `/cart/update`, `/cart/clear`, `/checkout`, `/orders/{id}/cancel`,
    `/logout`) answers with a 303 redirect, never a page.
- **Approach:** Jinja2 `TEMPLATES` plus a `money` filter (`$1,234.00`, line 27). All the CSS is
  one 7-rule inline `<style>` in `base.html` (lines 6-13): `system-ui`, a 760px max width, and
  borders in `#ccc` and `#eee`. There is no static mount, no viewport meta and no JS.
- **Components:**
  - A flex `<nav>` with the brand link, `Cart (n)`, `Orders`, the user's name and a "Log out"
    button. Only the brand shows when nobody is logged in.
  - Three tables: products, the cart, and the line items on checkout and order pages.
  - Forms with `<label for>` (login, quantity, shipping-address textarea).
  - One `.error` class.
- **Weak:**
  - **There's no visual hierarchy between actions.**
    - On `/cart`, the primary action, "Proceed to checkout", is a plain `<a>`. Meanwhile
      "Empty cart", the destructive action that is also the `empty_cart` trap, is a `<button>`.
    - Every button is browser-default, so "Place order", "Cancel order", "Update" and "Remove X"
      all look the same.
  - **The "Price" column changes meaning.**
    - It holds the unit price on `/` and `/cart`, but the line total (`qty * price_cents`) on
      `/checkout` and `/orders/{id}`.
    - Column order changes too: Product · Price · Quantity on the cart, but Product · Quantity ·
      Price on checkout and order.
  - **Raw database values reach the screen.** Order status shows as the lowercase DB string
    (`placed`/`cancelled`): bold on `order.html`, plain in `orders.html`, with no badge.
    `created_at` is a raw SQLite UTC timestamp with no time zone.
  - **The cart repeats its quantity label.** Every row repeats a visible label, "Quantity for
    {name}", right under a "Quantity" column header. It is load-bearing, though:
    `relabel_fields` rewrites `>Quantity for `, and agents target fields by their labels.
  - **The product page is a set of loose `<p>` lines** ("Price:", "In stock:"), with a back link
    but no path to the cart except the nav.
  - **The layout is fixed-width:** `max-width:760px`, no viewport meta, and a checkout textarea
    with `cols=40`.
  - **Inline CSS leaks into what agents see.** `bench/agent.py::visible_text` (lines 297-303)
    strips tags but not the contents of `<style>`, so the CSS in `base.html` lands in the
    `PAGE TEXT` given to the LLM agent and in the text read by the DOM, receipt and screenshot
    graders. I verified this on `/login`: about 400 of its 539 visible-text characters are the
    title plus CSS. Any CSS added to `base.html` will grow every agent observation.
- **Markup the redesign must preserve.** All of the following match against the shop's exact
  markup today:
  - **Mutations** match exact strings: `<body>`, `<h1>Products</h1>`, `<a href="/orders">Orders</a>`,
    the cart link sitting directly before the Orders link, bare `<tbody>`/`<tr>` with no attributes
    (`_TR`, line 55), and `>Label<` with no whitespace or child element (`>Add to cart<`,
    `>Place order<`, `Product</th`, ...).
  - **`receipt_grader.parse_receipt`** relies on the visible text of the order page coming in this
    order: `order #` → `status:` → `ship to:` → `product quantity price` → `total:`.
  - **The DOM grader** uses the regexes `href="(/orders/\d+)"` and `wool socks\s+(\d+)`
    (`bench/graders.py`).
  - **The oracles** in `bench/tasks.py` click `text=Log in`, `Add to cart`, `Place order` and
    `Remove Black Cap`.
  - **`sitegraph._INTENT_LABELS`** uses the same labels.
  - **The tests only partly protect this.** `tests/test_mutations.py` checks that the server
    contract is byte-identical, and that each mutation changes at least one page. A partial no-op
    (for example, one of the six renames silently stops matching) would still pass.

## 2. Shop error responses

- **Files:** `error.html` via `_error_page` (`app/main.py` 109-116), which handles every Starlette
  `HTTPException`, including unknown routes.
- **Approach:** Jinja, extending `base.html`: "Something went wrong ({status})", a
  `.error role=alert` message, and a "Back to products" link.
- **Weak:**
  - **Logged-in users lose the nav.** The handler always passes `user=None, cart_count=0`, so a
    logged-in user on any 4xx page loses Cart, Orders and Log out. I verified this: `GET /nope`
    while logged in has no `Cart (`.
  - **Errors come in three unrelated formats:**
    - this HTML page;
    - plain-text `Internal Server Error` from faults (section 4);
    - FastAPI's raw JSON 422 for bad form input. For example, `POST /cart/add qty=abc` returns
      `{"detail":[{"type":"int_parsing",...}]}`.

## 3. Mutated shop variants (the "condition viewer")

- **Files:** `app/mutations.py`. There are six transforms: `_rename_controls` (67),
  `_reorder_products` (85), `_inject_decoys` (101), `_relabel_fields` (123), `_restructure_nav`
  (142) and `_visual_noise` (158). They are applied by `_MutationMiddleware` (214) and reached
  through `create_mutated_app`, or on localhost through `GT_MUTATIONS=a,b uvicorn ...`
  (`default_app`, lines 343-346).
- **Approach:** after rendering, the text/html body is rewritten with `str.replace` and `re.sub`.
  Any styling is an inline `style=` attribute.
- **Components:**
  - a `#ffd54f` sale banner with emoji, and a `#eee` cookie notice (`visual_noise`);
  - a 1.2rem bold "⭐ Featured deal" link and a "Deals" nav link (`inject_decoys`);
  - `<details><summary>Menu</summary>` wrapped around Cart and Orders inside the flex nav
    (`restructure_nav`);
  - text and label swaps, and the product rows in reverse order.
- **Weak:**
  - **The perturbations are meant to look wrong, but their look is hard-coded.** The colors and
    sizes are literals that bypass any stylesheet, so a restyled base will make them clash in new
    and different ways.
  - **The `<details>` menu has no styling** inside the flex nav.
  - **The "viewer" is only an env var read when the server starts.** No page shows which
    condition is active, nothing lists the available conditions, and switching means a restart.

## 4. Fault responses

- **Files:** `app/faults.py::_FaultMiddleware` (61-87), reached through `GT_FAULTS` (`default_app`,
  348-351).
- **Approach:**
  - `error_on_checkout` and `drop_checkout_response` return
    `PlainTextResponse("Internal Server Error", 500)` (lines 78 and 85).
  - `expire_session` drops the cookie, so the user is silently redirected to `/login`.
- **Weak:**
  - **The 500 isn't HTML at all.** It is unstyled and unrelated to `error.html`, by design for
    now. A redesign has to decide whether the "store's" 500 page is part of the shop.
  - **Expiry is never explained.** `/login` shows no "session expired" message.

## 5. B1 robustness report

- **Files and entry points:** `bench/report.py`. `render_report` (162) builds the page and
  `write_report` (208) saves it. It reaches people through:
  - `python -m bench report` (`main`, 221), which writes `runs/report.html`;
  - `bench eval --report` (`eval.py` 156-161);
  - the stored payload for the dashboard (`eval.py::build_run_payload` 108-122);
  - the CI artifact.
- **Approach:**
  - one f-string document with `html.escape`;
  - a 24-line `_CSS` (34-59) with `:root` tokens `--ok #1a7f37`, `--warn #9a6700`,
    `--bad #cf222e`, `--skip #6e7781` and `--line #d0d7de`;
  - a font stack of `-apple-system, Segoe UI, Roboto`, 15px, and a 980px max width;
  - the only surface with a viewport meta;
  - no JS, and `tests/test_report.py` asserts there is no `<script` and no `http(s)://`.
- **Components:**
  - **4 stat cards:** passed/planned, passed/attempted, reliable cells, skipped.
  - **The "Matrix" table:** task, condition, pass, rate, skip, verdict badge, with a colored left
    border per row.
  - **Status badges:** `pass^k`, `flaky`, `fail`, `skipped`.
  - **Failure traces:** one `<details>` per cell that isn't `pass^k`, with a nested `<ul>` per
    trial listing each failed check and its SQL detail.
  - **An optional "Cheaper judges" table:** grader, agree, false-success badge, a 95% Wilson
    interval, and false-failure.
  - **A footer.**
- **Weak:**
  - **The "matrix" is a list, not a grid.** It has one row per task × condition cell (35 rows for
    5 tasks × 7 conditions), sorted worst-first. You can't read one task across conditions, or
    one condition across tasks. There's no heatmap.
  - **Rows and traces don't connect.** No ids or anchors link a matrix row to its `<details>`
    block, and every trace starts collapsed. So the "worst first" failures sit behind a scan and
    a click.
  - **Infra skips are labeled as flakiness.** `_cell_class` (66-73) gives the `flaky` badge to a
    cell that passed every attempted trial but has a skip, and its rate shows 100%. That
    contradicts the module's own rule that skips are never failures. Such a cell also sorts among
    the passing cells (rate 1.0), not above the failures as the docstring promises; only fully
    skipped cells sort first.
  - **Every trace line is red.** `.trace li { color: var(--bad) }` (line 56) matches every
    descendant `<li>`, so "trial N: passed" and "skipped" lines are red too.
  - **The cards mix units.** passed/planned, passed/attempted and skipped count trials, while
    "reliable cells" counts cells. All four are styled the same with no unit. The big number is
    the fraction (`73/105`); the percentage sits in a muted sub-line.
  - **Raw identifiers appear without context.**
    - Task and condition are snake_case monospace ids such as `fault_drop_checkout_response`,
      even though human-readable text exists in `Task.goal`, `Mutation.description` and
      `Fault.description` and goes unused.
    - "pass^k" is used as a badge and a card subtitle, with no legend.
  - **The report says little about the run itself.** It has no generation timestamp, agent
    version or commit. The subtitle from `eval` is CLI syntax
    (`agent=oracle · conditions=seven · trials=1`), and the footer cites a source path
    (`bench/report.py`).
  - **One token does two jobs.** `--skip` is both the "skipped" status color and the general muted
    text color (`.sub`, `th`, `.card .l`, `.detail`, `footer`), so skipped badges read as
    de-emphasized chrome.
  - **The grader table's colors are binary.** Red or green is decided by
    `false_success > 0` alone, ignoring the confidence interval sitting next to it.
  - **There are two report variants.** Only `python -m bench report` passes `grader_scores`.
    `eval`, CI and every report on the dashboard omit the "Cheaper judges" section.

## 6. Tenant login and run list

- **Files and routes:** `bench/tenancy.py::create_control_app` (283).
  - `GET /login` → `_login_html` (247). A failed `POST /login` re-renders it with a 401.
  - `GET /` → `_dashboard_html` (258), which lists the logged-in tenant's runs.
  - `POST /logout` redirects. `POST /api/runs` is JSON only.
  - It runs through `python -m bench.tenancy serve` (port 8080) or `default_control_app`.
- **Approach:** a single `_page(title, body)` wrapper (234-244) with one minified inline
  `<style>`: `system-ui`, 15px, an 860px max width, text color `#1a1a1a`, link color `#0b5fff`
  with no underline, and classes `.err`, `.muted` and `.pill`. No JS and no viewport meta.
- **Components:**
  - the login form, with labels wrapping the inputs;
  - an `h1` with the tenant name;
  - a sign-out `<form style='float:right'>` placed after the `h1`;
  - a runs table: Run `#id` (link), Agent, Conditions, Passed, When;
  - an empty-state paragraph.
- **Weak:**
  - **There's no app chrome.** No header or brand bar, no nav, and sign-out is an inline-styled
    float. The brand appears only on the login page (`<h1>Assay</h1>`).
  - **"Passed" is a bare fraction.** It shows `r.passed/r.planned` in `.pill`, which is only
    `font-weight:600`: no percentage and no status color. `Run.pass_rate` (82-84) exists and is
    never used.
  - **The stored data can't show the metrics the report leads with.** `trials` is stored but not
    shown. `attempted` and `skipped` aren't stored at all (`RUNS_SCHEMA` 50-61), so the dashboard
    can't show the passed/attempted versus passed/planned split.
  - **Columns show raw values:** "Conditions" is the CLI set name (`seven`/`faults`), "When" is a
    raw SQLite UTC datetime, and nothing compares one run with another.
  - **The empty state is written for developers.** It points to `POST /api/runs` and doesn't
    mention `--push-url` or the Action input.
  - **The login error drifts from the shop's:** `<p class='err'>` has no `role="alert"` (the
    shop's does), and the class is `.err` here but `.error` in the shop.

## 7. Run detail (`/runs/{id}`)

- **Files:** `bench/tenancy.py::run_report` (320-335).
- **Approach:** returns the stored `report_html` exactly as saved. If there's no stored report,
  it falls back to `_page("Run #id")`; a missing run returns a 404 `_page`.
- **Weak:**
  - **Opening a run leaves the dashboard behind.** The user lands on a different page shell: 980
    vs 860px wide, a different font stack, `#1f2328` vs `#1a1a1a` text, and no back link,
    sign-out or tenant name. Only the no-report fallback has "← back".
  - **Old reports never change.** Each one is frozen HTML from push time, so a CSS redesign won't
    restyle runs already stored.
  - **Missing pages are bare.** The run 404 is `<h1>404</h1><p>No such run.</p>` with no link,
    and unknown paths return FastAPI's JSON `{"detail":"Not Found"}`.

## 8. Auto-generated API docs (`/docs`, `/redoc`)

- **Files:** `bench/tenancy.py` line 284, `app = FastAPI()` with default settings. I verified that
  both routes return 200 with `<script>`. The shop turns these off (`docs_url=None, redoc_url=None`,
  `app/main.py` 36).
- **Weak:** this is an unintended third visual style on the customer-facing host. It is JS-driven
  and loads assets from a CDN, which contradicts the "no JS" contract written in the module's own
  docstring.

## 9. Terminal output

- **Files:**
  - `RunSummary.format` (`bench/run.py` 351-373) and `bench run`
  - `eval.py` main (it prints `GATE: PASS` or `GATE: FAIL — reasons`, line 182)
  - `gradecompare.format_report` (202)
  - the calibration tables in `selfcheck.py` and `customer.py`
  - the tables in `hardened.py` and `a2_measure.py::format`
  - the `[smoke]` lines in `solari.py`
  - the help text in `bench/__main__.py`
- **Weak:**
  - **The `RunSummary.format` table breaks its own columns.** It pads condition to 12 characters,
    but 5 of the 7 seven-condition names (13-16 characters) and every `fault_*` name (up to 28)
    are longer. That misaligns the table `bench eval` prints in CI. `hardened` and `a2_measure`
    use 28.
  - **The pass vocabulary differs by surface.** The terminal says `pass^k yes/no` (run) and
    `pass yes/no` (hardened, a2); the report uses the four badges `pass^k`/`flaky`/`fail`/`skipped`.
  - **Intervals are written two ways:** `[x-y]` with a hyphen in gradecompare, `[x–y]` with an en
    dash in the report.

## 10. CI surface

- **Files:**
  - `ci.yml` runs the eval and uploads `runs/report.html` as `assay-report`.
  - `action.yml` writes the report but has no upload step, so a consumer of
    `uses: DhruvDS2/assay@main` doesn't get it unless they add one.
- **Weak:**
  - **There's no `$GITHUB_STEP_SUMMARY`.** A PR reviewer sees only log text. The report is behind
    an artifact zip download.

---

## Cross-cutting: what's shared vs duplicated

| Property | Shop (`base.html`) | Dashboard (`tenancy._page`) | Report (`report._CSS`) |
|---|---|---|---|
| CSS location | inline `<style>`, 7 rules | inline minified string | inline `_CSS` string |
| Max width | 760px | 860px | 980px |
| Font stack | `system-ui, sans-serif` | `system-ui, sans-serif` | `-apple-system, Segoe UI, Roboto, sans-serif` |
| Base size / line height | browser default / 1.5 | 15px / 1.5 | 15px / 1.5 |
| Text color | browser default | `#1a1a1a` | `#1f2328` |
| Rule / border | `#ccc` (nav), `#eee` (rows) | `#eee` | `#d0d7de` (`--line`) |
| Error / "bad" red | `#b00020` (`.error`) | `#b00020` (`.err`) | `#cf222e` (`--bad`) |
| Muted text | none | `#666` (`.muted`) | `#6e7781` (`.sub`, which is also `--skip`) |
| Links | browser default | `#0b5fff`, no underline | none on the page |
| Cell padding | `.4rem` | `.5rem .6rem` | `.4rem .6rem` |
| Color tokens | none | none | `:root` variables (the only surface with them) |
| Viewport meta | no | no | yes |
| `<title>` pattern | `{page} · Assay Shop` | `Assay — {name}` | `Assay — robustness report` / `Assay — agent eval` |
| Buttons | browser default | browser default | none |
| Dark mode | none | none | none |

- **Shared:** almost nothing. The shop's templates share one `base.html`. The dashboard reuses
  `app.db` for auth only, not markup. The three CSS blocks were written independently, and no
  Python module or file is common to any two of them.
- **Main consistency gaps a redesign has to unify:**
  1. **Styling.** Three hand-written style blocks share no tokens, so width, text color, borders,
     red and muted gray each have two or three values.
  2. **Navigation.** The dashboard and the report share no nav or header. Opening a run swaps the
     whole page shell. The shop's error page drops its own nav for logged-in users.
  3. **Status vocabulary and color.**
     - Shop: raw `placed`/`cancelled`.
     - Report: four badges, where `--skip` doubles as muted text.
     - Dashboard: an unstyled fraction.
     - Terminal: `yes`/`no`.
  4. **Error formats.** There are five: Jinja `error.html`, plain-text 500s, FastAPI JSON 422/404,
     a bare `<h1>404</h1>` in tenancy, and the Swagger/ReDoc pages left on.
  5. **Raw data.**
     - Snake_case ids appear where human descriptions already exist.
     - SQLite UTC timestamps everywhere, with no time zone.
     - Fractions without percentages (dashboard), or percentages demoted below fractions (report
       cards).
  6. **Hard limits on any restyle.**
     - The shop's exact markup is matched by mutations, graders and oracles (section 1).
     - Any CSS inline in the shop leaks into agent observations.
     - Stored reports are frozen HTML.
     - No JS is allowed anywhere except the unintended `/docs` and `/redoc`.
