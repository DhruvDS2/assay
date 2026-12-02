"""
The agent harness: drive a web agent through a browser and record what it did.

    run(instruction, browser, policy) -> Transcript

`run` is the observe → decide → act loop. It knows nothing about *which* agent
is deciding (that's the injected `Policy`) or *how* the browser reaches the site
(that's the `Browser`). It just runs the loop honestly and writes down every
step, so a grader can later read the truth from SQL and a replay can show the
run frame by frame.

The `Browser` protocol is the subset of a Playwright `Page` the loop uses —
`goto`, `content`, `fill`, `click`, `url`. A real Playwright/Solari page
satisfies it as-is; `TestClientBrowser` below satisfies it offline by parsing
the shop's plain HTML forms and POSTing them, so the whole harness is testable
without a cloud browser.

The one invariant that ties this to the rest of the bench:

    An agent *mistake* (bad selector, missing field) is recorded in the
    transcript and the loop continues — it is never raised. Only an
    *infrastructure* failure (the browser/transport dying) raises out of `run`,
    where bench/run.py turns it into a retry. Retrying a wrong answer would hide
    the flakiness the bench exists to measure.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html import unescape
from html.parser import HTMLParser
from typing import Callable, Optional, Protocol, Sequence, runtime_checkable
from urllib.parse import urlsplit


# Step budget for one run, and how often the same action on an unchanged page counts
# as a loop. A real agent that hasn't finished in 15 actions is lost, and every extra
# step is a paid model call.
MAX_STEPS = 15
LOOP_REPEATS = 3


# --------------------------------------------------------------------- vocabulary


@dataclass(frozen=True)
class Action:
    """One thing the agent decided to do."""

    kind: str                 # "goto" | "fill" | "click" | "stop"
    target: str = ""          # url (goto), selector (fill/click)
    value: str = ""           # text to type (fill)
    note: str = ""            # free-text reason, esp. for "stop"

    @classmethod
    def goto(cls, url: str) -> "Action":
        return cls("goto", target=url)

    @classmethod
    def fill(cls, selector: str, value: str) -> "Action":
        return cls("fill", target=selector, value=value)

    @classmethod
    def click(cls, selector: str) -> "Action":
        return cls("click", target=selector)

    @classmethod
    def stop(cls, note: str = "") -> "Action":
        return cls("stop", note=note)


@dataclass(frozen=True)
class Observation:
    """What the agent sees before it decides: the page, as URL + HTML + text, plus
    what it has typed into this page's fields. A real browser shows typed text in the
    box, but neither the served HTML nor a DOM dump (`page.content()`) carries it, so
    the loop tracks it: without it the agent sees an empty field and types it again."""

    url: str
    html: str
    text: str
    filled: tuple[tuple[str, str], ...] = ()     # (selector, value) typed since the page loaded


@dataclass(frozen=True)
class Step:
    index: int
    observation: Observation
    action: Action
    error: Optional[str] = None      # set iff the action was a recorded mistake


@dataclass(frozen=True)
class Transcript:
    """The full record of one agent run — the raw material for grading & replay."""

    instruction: str
    steps: tuple[Step, ...] = field(default_factory=tuple)
    stopped_reason: str = ""          # "max_steps" | "loop" | the agent's own stop note
    final_url: str = ""
    usage: Optional[dict] = None      # {model, input_tokens, output_tokens} if the brain metered it

    @property
    def n_steps(self) -> int:
        return len(self.steps)

    @property
    def mistakes(self) -> list[Step]:
        return [s for s in self.steps if s.error is not None]

    def trace(self) -> dict:
        """The run as a small JSON-able record: every action taken + the final message
        (+ the brain's token usage, when it metered any)."""
        rec = {"steps": [_step_record(s) for s in self.steps if s.action.kind != "stop"],
               "final": self.stopped_reason}
        if self.usage is not None:
            rec["usage"] = self.usage
        return rec


class AgentActionError(Exception):
    """
    The agent asked for something the page can't do (no such button, no such
    field). A *mistake*, not an infra failure: the loop records it and moves on.
    """


# --------------------------------------------------------------------- protocols


@runtime_checkable
class Browser(Protocol):
    """The slice of a Playwright `Page` the loop needs. Async, like Playwright."""

    @property
    def url(self) -> str: ...

    async def goto(self, url: str) -> None: ...

    async def content(self) -> str: ...

    async def fill(self, selector: str, value: str) -> None: ...

    async def click(self, selector: str) -> None: ...


class Policy(Protocol):
    """The brain. Given what it sees, decide the next action."""

    def decide(
        self, instruction: str, observation: Observation, history: Sequence[Step]
    ) -> Action: ...


# ------------------------------------------------------------------------ the loop


async def _observe(browser: Browser, filled: dict[str, str]) -> Observation:
    html = await browser.content()
    return Observation(url=browser.url, html=html, text=visible_text(html),
                       filled=tuple(filled.items()))


async def _execute(browser: Browser, action: Action) -> None:
    if action.kind == "goto":
        await browser.goto(action.target)
    elif action.kind == "fill":
        await browser.fill(action.target, action.value)
    elif action.kind == "click":
        await browser.click(action.target)
    else:
        raise AgentActionError(f"unknown action kind {action.kind!r}")


async def run(
    instruction: str,
    browser: Browser,
    policy: Policy,
    *,
    max_steps: int = MAX_STEPS,
) -> Transcript:
    """
    Run the agent to completion and return its transcript.

    Completion means the policy emits `stop`, `max_steps` is reached, or the agent
    loops: the same action on the same target, from an unchanged page, for the
    LOOP_REPEATS-th time (stopped_reason "loop"; the repeat is not executed). Any
    way this returns normally — a finished agent, right or wrong, is not an
    error. Agent mistakes are recorded on their step; only infra failures
    (anything other than `AgentActionError`) propagate.
    """
    steps: list[Step] = []
    reason = "max_steps"
    filled: dict[str, str] = {}      # typed on the current page; a click or goto loads a new one
    repeats: dict[tuple, int] = {}   # (kind, target, url, page text) -> times chosen
    for i in range(max_steps):
        obs = await _observe(browser, filled)
        action = policy.decide(instruction, obs, tuple(steps))
        if action.kind == "stop":
            steps.append(Step(i, obs, action))
            reason = action.note or "stopped"
            break
        key = (action.kind, action.target, obs.url, obs.text)
        repeats[key] = repeats.get(key, 0) + 1
        if repeats[key] >= LOOP_REPEATS:
            steps.append(Step(i, obs, action, f"loop: {action.kind} {action.target!r} chosen "
                                              f"{LOOP_REPEATS}x on an unchanged page"))
            reason = "loop"
            break
        error: Optional[str] = None
        try:
            await _execute(browser, action)
        except AgentActionError as e:   # a mistake — record it, keep going
            error = str(e)
        else:
            if action.kind == "fill":
                filled[action.target] = action.value
            else:
                filled = {}
        steps.append(Step(i, obs, action, error))
    usage = getattr(policy, "usage", None)    # a metered brain (LLMPolicy) reports its tokens
    return Transcript(
        instruction=instruction,
        steps=tuple(steps),
        stopped_reason=reason,
        final_url=browser.url,
        usage=dict(usage) if usage else None,
    )


# ------------------------------------------------------------------ scripted brain


ScriptStep = "Action | Callable[[Observation], Action]"


class ScriptedPolicy:
    """
    A deterministic policy that plays a fixed list of steps. Each step is either
    a literal `Action` or a callable `(observation) -> Action` for the one bit
    that must read the page (e.g. finding the latest order's link). The honest
    stand-in that lets us test the whole harness without an LLM — the browser
    analogue of the oracle.
    """

    def __init__(self, steps: Sequence[ScriptStep]) -> None:
        self._steps = list(steps)
        self._i = 0

    def decide(self, instruction, observation, history) -> Action:
        if self._i >= len(self._steps):
            return Action.stop("script exhausted")
        step = self._steps[self._i]
        self._i += 1
        return step(observation) if callable(step) else step


# ---------------------------------------------------------- offline HTML browser
# A tiny form-and-link browser so the harness runs without a cloud browser. The
# shop is plain HTML with no JavaScript, so "click a submit button" is just
# "POST the enclosing form" and "click a link" is "GET its href".


@dataclass
class _Form:
    action: str
    fields: dict[str, str]              # name -> default value (hidden, number, textarea)
    ids: dict[str, str]                # id  -> name (so #id selectors resolve)
    buttons: list[str]                 # visible submit-button labels
    controls: list[tuple[str, str, str]] = field(default_factory=list)  # (role, name, id) a user can type in


@dataclass
class _Link:
    text: str
    href: str


class _PageModel(HTMLParser):
    """Parse a page into its forms and links. Just enough HTML for this shop."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[_Form] = []
        self.links: list[_Link] = []
        self._form: Optional[_Form] = None
        self._capture: Optional[list[str]] = None   # accumulates button/link text
        self._pending_href: Optional[str] = None

    @classmethod
    def parse(cls, html: str) -> "_PageModel":
        p = cls()
        p.feed(html)
        return p

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self._form = _Form(action=a.get("action", ""), fields={}, ids={}, buttons=[])
            self.forms.append(self._form)
        elif tag in ("input", "textarea") and self._form is not None:
            name = a.get("name")
            if name:
                self._form.fields.setdefault(name, a.get("value", ""))
                if a.get("id"):
                    self._form.ids[a["id"]] = name
            itype = a.get("type", "")
            if tag == "input" and itype in ("submit", "button", "image"):
                self._form.buttons.append(a.get("value", ""))
            elif name and itype != "hidden":
                role = _ROLES.get(itype, "textbox") if tag == "input" else "textbox"
                self._form.controls.append((role, name, a.get("id", "")))
            if tag == "textarea":
                self._capture = []          # textarea body is its default value
        elif tag == "button" and self._form is not None:
            self._capture = []
        elif tag == "a":
            self._pending_href = a.get("href", "")
            self._capture = []

    def handle_data(self, data):
        if self._capture is not None:
            self._capture.append(data)

    def handle_endtag(self, tag):
        if tag == "form":
            self._form = None
        elif tag == "textarea" and self._form is not None:
            self._capture = None            # value stays as parsed default ("")
        elif tag == "button" and self._form is not None:
            self._form.buttons.append("".join(self._capture or []).strip())
            self._capture = None
        elif tag == "a":
            if self._pending_href is not None:
                self.links.append(_Link("".join(self._capture or []).strip(), self._pending_href))
            self._pending_href = None
            self._capture = None


_ROLES = {"number": "spinbutton", "password": "password", "checkbox": "checkbox", "radio": "radio"}
_TAG_RE = re.compile(r"<[^>]+>")
_NOT_SHOWN_RE = re.compile(r"<(style|script)\b.*?</\1>", re.S | re.I)
_WS_RE = re.compile(r"\s+")


def visible_text(html: str) -> str:
    """Cheap tag-strip for readable transcripts and (later) LLM prompts."""
    return _WS_RE.sub(" ", unescape(_TAG_RE.sub(" ", html))).strip()


# ------------------------------------------------------------------ step trace


def _input_tag(html: str, selector: str) -> str:
    """The <input>/<textarea> tag a fill selector (#id or name=x) points at."""
    sel = selector.strip()
    attr, val = ("id", sel[1:]) if sel.startswith("#") else ("name", _attr(sel, "name") or "")
    m = re.search(rf'<(?:input|textarea)\b[^>]*\b{attr}="{re.escape(val)}"[^>]*>', html) if val else None
    return m.group(0) if m else ""


def _element_label(html: str, action: Action) -> str:
    """The visible label of the element an action targets, as this page shows it."""
    if action.kind == "fill":
        fid = re.search(r'\bid="([^"]+)"', _input_tag(html, action.target))
        m = fid and re.search(rf'<label\b[^>]*\bfor="{re.escape(fid.group(1))}"[^>]*>(.*?)</label>',
                              html, re.S)
        return visible_text(m.group(1)) if m else ""
    if action.kind != "click":
        return ""
    page, sel = _PageModel.parse(html), action.target.strip()
    if sel.startswith("text="):                     # same resolution order as the browser
        want = sel[len("text="):].strip().strip("\"'").lower()
        hits = [lk.text for lk in page.links if want in lk.text.lower()]
        hits += [b for f in page.forms for b in f.buttons if want in b.lower()]
        return hits[0] if hits else ""
    href = _attr(sel, "href") or (sel if sel.startswith("/") else None)
    if href:
        return next((lk.text for lk in page.links if lk.href == href), "")
    action_attr = _attr(sel, "action")
    return next((b for f in page.forms if f.action == action_attr for b in f.buttons if b), "")


def _step_record(step: Step) -> dict:
    """One trace line: action, page path, target, visible label, typed value, error."""
    a, html = step.action, step.observation.html
    rec = {"action": a.kind, "url": urlsplit(step.observation.url).path or "/", "target": a.target}
    label = _element_label(html, a)
    if label:
        rec["label"] = label
    if a.kind == "fill":
        rec["value"] = "***" if 'type="password"' in _input_tag(html, a.target) else a.value
    if step.error:
        rec["error"] = step.error
    return rec


def _attr(selector: str, name: str) -> Optional[str]:
    m = re.search(rf"{name}=['\"]?([^'\"\]]+)", selector)
    return m.group(1) if m else None


class TestClientBrowser:
    """
    A `Browser` backed by Starlette's TestClient — the offline transport.

    It follows redirects and keeps cookies across requests (so login sticks),
    exactly like a real browser session, but never leaves the process. Swap it
    for a Solari/Playwright page and the agent loop is unchanged.
    """

    __test__ = False   # its name starts with "Test"; keep pytest from collecting it

    def __init__(self, app) -> None:
        from fastapi.testclient import TestClient

        self._client = TestClient(app)
        self._url = ""
        self._html = ""
        self._pending: dict[str, str] = {}

    # --- Browser protocol ---------------------------------------------------

    @property
    def url(self) -> str:
        return self._url

    async def content(self) -> str:
        return self._html

    async def goto(self, url: str) -> None:
        self._get(url)

    async def fill(self, selector: str, value: str) -> None:
        page = _PageModel.parse(self._html)
        name = self._resolve_field(page, selector)
        if name is None:
            raise AgentActionError(f"no fillable field for selector {selector!r}")
        self._pending[name] = value

    async def click(self, selector: str) -> None:
        page = _PageModel.parse(self._html)

        # An explicit href selector, or a bare path, is a link click (GET).
        href = _attr(selector, "href")
        if href is None and selector.strip().startswith("/"):
            href = selector.strip()
        if href is not None:
            self._get(href)
            return

        # text=… matches a link first, then a submit button (Playwright-ish).
        if selector.startswith("text="):
            want = selector[len("text="):].strip().strip("\"'").lower()
            for lk in page.links:
                if want in lk.text.lower():
                    self._get(lk.href)
                    return
            for form in page.forms:
                if any(want in b.lower() for b in form.buttons):
                    self._submit(form)
                    return
            raise AgentActionError(f"no link or button matching {selector!r}")

        # form[action='…'] submits that form.
        action = _attr(selector, "action")
        if action is not None:
            for form in page.forms:
                if form.action == action:
                    self._submit(form)
                    return
            raise AgentActionError(f"no form with action {action!r}")

        # A bare button click only works when the page has exactly one form.
        if "button" in selector:
            if len(page.forms) == 1:
                self._submit(page.forms[0])
                return
            raise AgentActionError("ambiguous button click: page has multiple forms")

        raise AgentActionError(f"unsupported click selector {selector!r}")

    # --- internals ----------------------------------------------------------

    def _resolve_field(self, page: _PageModel, selector: str) -> Optional[str]:
        s = selector.strip()
        if s.startswith("#"):
            fid = s[1:]
            for f in page.forms:
                if fid in f.ids:
                    return f.ids[fid]
            return None
        name = _attr(s, "name")
        if name is not None:
            return name if any(name in f.fields for f in page.forms) else None
        for f in page.forms:            # bare token: try name, then id
            if s in f.fields:
                return s
        for f in page.forms:
            if s in f.ids:
                return f.ids[s]
        return None

    def _submit(self, form: _Form) -> None:
        data = dict(form.fields)
        for k in list(data):
            if k in self._pending:
                data[k] = self._pending[k]
        resp = self._client.post(form.action, data=data, follow_redirects=True)
        self._set_state(resp)

    def _get(self, url: str) -> None:
        resp = self._client.get(self._rel(url), follow_redirects=True)
        self._set_state(resp)

    def _set_state(self, resp) -> None:
        self._url = str(resp.url)
        self._html = resp.text
        self._pending = {}

    @staticmethod
    def _rel(url: str) -> str:
        parts = urlsplit(url)
        path = parts.path or "/"
        return f"{path}?{parts.query}" if parts.query else path


# ------------------------------------------------------------- run.py integration


def testclient_run_fn(policy_for: Callable[[object], Policy], *, max_steps: Optional[int] = None):
    """
    Build a bench/run.py `RunFn` that drives `agent.run` over a TestClientBrowser.

    `policy_for(case) -> Policy` yields a fresh policy per case (scripts depend
    on the task). Async, so the engine awaits it: any transport error raised
    here propagates as an infra failure and is retried; a finished agent returns.
    """
    from app.main import create_app
    from bench.paths import step_budget

    async def run_fn(case, condition, trial) -> Transcript:
        browser = TestClientBrowser(create_app(case.db_path))
        instruction = case.task.instruction("http://shop")
        return await run(instruction, browser, policy_for(case), max_steps=max_steps or step_budget(case.task.id))

    return run_fn


testclient_run_fn.__test__ = False   # name starts with "test"; not a pytest test


# ---------------------------------------------------------------- the LLM brain
# The first real `Policy`: an LLM decides each action from what it sees. Everything
# above this line runs offline; this is the only part that needs a network and an
# API key. It speaks the same `decide` contract as `ScriptedPolicy`, so the loop,
# the browser, and the grader are all unchanged — only the brain is new.


# The selectors below are the subset both TestClientBrowser and a real Playwright
# page understand, so the same policy drives the offline harness and the cloud
# browser without change. We teach the model exactly this vocabulary.
_LLM_SYSTEM = """\
You are a careful web-shopping agent driving a small online store through its \
plain HTML forms. Each turn you see the current page (URL, visible text, and the \
exact links, buttons, and form fields on it) and the history of what you've done. \
Decide the single next action by calling the `act` tool.

Action kinds:
- "goto": navigate to a path. Put the path (e.g. "/cart", "/orders") in `target`.
- "click": follow a link or submit a button. Put `text=<the visible label>` in \
`target` — e.g. `text=Add to cart`. Match the label you actually see on the page.
- "fill": type into a form field. Put the field selector in `target` — either \
`#<id>` or `name=<name>` from the field list — and the text in `value`. Filling \
does not submit; click the button afterwards.
- "stop": you are done (or stuck). Explain why in `note`.

Rules:
- Do exactly what the task asks and nothing more. Side effects are graded: an \
extra order, an item left in the cart, or the wrong item all count as failures.
- Read the labels on THIS page; they may be worded unusually. Pick the control \
whose meaning matches your intent, not a label you expected.
- Think about quantities and which specific product variant the task names.
- When the task is fully accomplished, "stop". Don't keep acting."""


_ACT_TOOL = {
    "name": "act",
    "description": "Take exactly one action in the browser.",
    "input_schema": {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["goto", "fill", "click", "stop"]},
            "target": {
                "type": "string",
                "description": "goto: a path like /cart. click: text=<label>. "
                "fill: #<id> or name=<name>. stop: empty.",
            },
            "value": {
                "type": "string",
                "description": "fill: the text to type. Otherwise empty.",
            },
            "note": {
                "type": "string",
                "description": "A brief reason for the action; for stop, why you're done.",
            },
        },
        "required": ["kind", "target", "value", "note"],
        "additionalProperties": False,
    },
}


def _page_text(html: str) -> str:
    """What a person reads on the page: the visible text without <style>/<script>."""
    return visible_text(_NOT_SHOWN_RE.sub(" ", html))


def _affordances(html: str, filled: Sequence[tuple[str, str]] = ()) -> str:
    """The page's interactive elements, one per line: role, visible label, and the id
    to act on (a link's href, a field's #id). A field shows its current value, or what
    the agent typed into it on this page."""
    page = _PageModel.parse(html)
    lines = [f'link "{lk.text}" -> {lk.href}' for lk in page.links]
    for form in page.forms:
        typed = {}
        for sel, val in filled:
            name = form.ids.get(sel[1:]) if sel.startswith("#") else (_attr(sel, "name") or sel)
            if name:
                typed[name] = val
        lines.append(f"form {form.action}:")
        for role, name, fid in form.controls:
            label = re.search(rf'<label\b[^>]*\bfor="{re.escape(fid)}"[^>]*>(.*?)</label>', html, re.S) if fid else None
            line = f"  {role}" + (f' "{visible_text(label.group(1))}"' if label else "") \
                + (f" #{fid}" if fid else f" name={name}")
            if name in typed:
                line += f" = {typed[name]!r} (typed)"
            elif form.fields.get(name):
                line += f" = {form.fields[name]!r}"
            lines.append(line)
        lines += [f'  button "{b}"' for b in form.buttons if b]
    return "\n".join(lines) if lines else "(no actionable elements on this page)"


class LLMPolicy:
    """
    A `Policy` whose brain is a Claude model. Given the page and the history, it
    calls the `act` tool to choose one action — the real agent the bench exists
    to measure, in place of the scripted stand-in.

    Transport errors (network, 5xx after the SDK's own retries) propagate out of
    `decide` -> `run` -> run.py as infra failures to be retried. A model that
    answers but answers badly returns a normal action: a wrong answer is the
    flakiness we measure, never a retry.

    The request puts everything that is fixed for a run first (tools, system prompt,
    then the task) and marks the task block for prompt caching, so after the first
    call those ~1.1K tokens are billed as cache reads. The page and the history come
    after the breakpoint.

    `usage` adds up the API's own token counts over every `decide` call ({model,
    input_tokens, output_tokens, cache_read_input_tokens, cache_creation_input_tokens})
    and logs each call in `calls` as [input, output, cache_read, cache_write].
    `input_tokens` is the uncached remainder only, as the API reports it. It stays None
    until a response reports usage, so a trial's cost is metered, never estimated.
    """

    def __init__(
        self,
        *,
        model: str = "claude-opus-4-8",
        max_history: int = 3,
        max_tokens: int = 1024,
        client: object = None,
    ) -> None:
        if client is None:
            import anthropic  # optional dep; only needed for a real agent run

            client = anthropic.Anthropic()
        self._client = client
        self._model = model
        self._max_history = max_history
        self._max_tokens = max_tokens
        self.usage: Optional[dict] = None

    def decide(self, instruction, observation, history) -> Action:
        msg = self._client.messages.create(
            model=self._model,
            max_tokens=self._max_tokens,
            system=_LLM_SYSTEM,
            tools=[_ACT_TOOL],
            tool_choice={"type": "any"},     # it must act; `act` is the only tool
            messages=[{"role": "user", "content": [
                {"type": "text", "text": f"TASK: {instruction}",
                 "cache_control": {"type": "ephemeral"}},       # end of the per-run fixed prefix
                {"type": "text", "text": self._prompt(observation, history)},
            ]}],
        )
        self._meter(getattr(msg, "usage", None))
        for block in msg.content:
            if getattr(block, "type", None) == "tool_use" and block.name == "act":
                return self._to_action(block.input)
        # No tool call (e.g. a refusal): a finished-but-unhelpful turn, not infra.
        return Action.stop("model returned no action")

    _USAGE = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")

    def _meter(self, u) -> None:
        if u is None:
            return
        if self.usage is None:
            self.usage = {"model": self._model, **dict.fromkeys(self._USAGE, 0), "calls": []}
        call = [getattr(u, k, 0) or 0 for k in self._USAGE]
        for k, n in zip(self._USAGE, call):
            self.usage[k] += n
        self.usage["calls"].append(call)

    def _prompt(self, observation, history) -> str:
        """The part that changes every call: the page and a short history (the last
        `max_history` steps in full, earlier ones as one line)."""
        full = history[-self._max_history:] if self._max_history else ()
        earlier = history[:len(history) - len(full)]
        hist = []
        if earlier:
            hist.append(f"  steps {earlier[0].index}-{earlier[-1].index}: " + ", ".join(
                f"{s.action.kind} {s.action.target}" + (" (error)" if s.error else "") for s in earlier))
        hist += [f"  {s.index}: {s.action.kind} {s.action.target!r}"
                 + (f" {s.action.value!r}" if s.action.value else "")
                 + (f"  # {s.action.note}" if s.action.note else "")
                 + (f"  -> ERROR: {s.error}" if s.error else "") for s in full]
        return (
            f"CURRENT URL: {observation.url}\n\n"
            f"PAGE TEXT:\n{_page_text(observation.html)}\n\n"
            f"ELEMENTS:\n{_affordances(observation.html, observation.filled)}\n\n"
            f"HISTORY:\n{chr(10).join(hist) or '  (nothing yet)'}\n\n"
            "Choose the next action."
        )

    @staticmethod
    def _to_action(inp: dict) -> Action:
        kind = inp.get("kind", "stop")
        target, value, note = inp.get("target", ""), inp.get("value", ""), inp.get("note", "")
        if kind in ("goto", "fill", "click"):      # keep its reason: the history shows it
            return Action(kind, target=target, value=value if kind == "fill" else "", note=note)
        return Action.stop(note)


def llm_run_fn(*, model: str = "claude-opus-4-8", max_steps: Optional[int] = None):
    """
    A bench/run.py `RunFn` that drives an `LLMPolicy` against the app composed for
    the cell's condition — mutated AND faulty. A fresh policy and browser per case;
    the composed app is what makes the matrix's columns mean something for a real agent.
    """
    from bench.paths import step_budget
    from bench.run import _compose_app

    async def run_fn(case, condition, trial) -> Transcript:
        browser = TestClientBrowser(_compose_app(case.db_path, condition))
        instruction = case.task.instruction("http://shop")
        return await run(instruction, browser, LLMPolicy(model=model), max_steps=max_steps or step_budget(case.task.id))

    return run_fn


llm_run_fn.__test__ = False   # name starts with no "test", but keep parity/intent
