"""
An RL interface to Assay: a Gymnasium env over the in-process shop.

One episode is one task on a fresh case database, served in-process (Starlette's
TestClient: no network, no Solari, no API key). The agent acts on the page the way the
LLM agent does, by picking one of its elements, and the SQL grader turns the database
into reward. Spec in docs/rl.md.

  observation  text: the URL path, the page's visible text, and its elements numbered
               [i] (role, visible label, id), the token-diet format the LLM agent reads
  action       (index, text): index into the current page's elements; `text` is typed
               when the element is a field and ignored otherwise. A bare int also works.
  reward       -0.01 per step; +1 when every check passes; -0.5 when a side-effect check
               fails (an extra order, the wrong record changed). info["checks"] holds the
               named check results after every step.
  terminated   every check passed, or a side effect landed (it can't be undone)
  truncated    max_steps reached (default: the task's shortest path + 5, at least 15)

    pip install -e ".[rl]"
    env = AssayEnv("empty_cart", "clean", start_logged_in=True)
    obs, info = env.reset()                 # info["instruction"] is the goal in English
"""

from __future__ import annotations

import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

import gymnasium as gym
from gymnasium import spaces

from bench.agent import TestClientBrowser, _PageModel, _page_text, visible_text
from bench.compare import _double_action
from bench.env import build_seed, prepare_case
from bench.grader import grade
from bench.model import Task
from bench.paths import step_budget
from bench.run import Condition, _compose_app, full_conditions
from bench.tasks import ALICE, TASKS

STEP_COST, SUCCESS, SIDE_EFFECT = 0.01, 1.0, -0.5
MAX_ELEMENTS = 64                                      # the action index space; pages have far fewer
_TEXT = frozenset(chr(i) for i in range(32, 0x3000)) | {"\n"}   # any character a page or an agent types


@dataclass(frozen=True)
class Element:
    """One thing on the page the agent can act on."""

    role: str           # link | button | textbox | spinbutton | password | checkbox | radio
    label: str          # the visible label
    target: str         # link: its href; field: #id or name=...; button: its form's action
    form: int = -1      # buttons and fields: index of their form on the page
    name: str = ""      # fields: the form field name
    value: str = ""     # fields: the value the page pre-fills

    @property
    def typeable(self) -> bool:
        return self.role not in ("link", "button")


def page_elements(html: str) -> list[Element]:
    """Links, then each form's fields and buttons, in page order (capped at MAX_ELEMENTS)."""
    page = _PageModel.parse(html)
    out = [Element("link", lk.text, lk.href) for lk in page.links]
    for i, form in enumerate(page.forms):
        for role, name, fid in form.controls:
            m = re.search(rf'<label\b[^>]*\bfor="{re.escape(fid)}"[^>]*>(.*?)</label>', html, re.S) if fid else None
            out.append(Element(role, visible_text(m.group(1)) if m else name,
                               f"#{fid}" if fid else f"name={name}", i, name, form.fields.get(name, "")))
        out += [Element("button", b, form.action, i) for b in form.buttons if b]
    return out[:MAX_ELEMENTS]


class AssayEnv(gym.Env):
    metadata = {"render_modes": []}

    def __init__(self, task: Task | str, condition: Condition | str = "clean",
                 max_steps: Optional[int] = None, start_logged_in: bool = False):
        """`start_logged_in` skips the login form (the episode opens on the product list),
        so training spends its steps on the task. `max_steps` defaults to the task's
        shortest path from that start plus 5, at least 15 (bench.paths)."""
        self.task = task if isinstance(task, Task) else next(t for t in TASKS if t.id == task)
        conds = {c.name: c for c in full_conditions()}
        self.condition = condition if isinstance(condition, Condition) else conds[condition]
        self.start_logged_in = start_logged_in
        self.max_steps = max_steps or step_budget(self.task.id, start="logged_in" if start_logged_in else "login")
        self.action_space = spaces.Tuple((spaces.Discrete(MAX_ELEMENTS),
                                          spaces.Text(256, min_length=0, charset=_TEXT)))
        self.observation_space = spaces.Text(100_000, min_length=0, charset=_TEXT)
        self._tmp = tempfile.TemporaryDirectory(prefix="assay-rl-")
        self._seed = build_seed(Path(self._tmp.name) / "seed.db")   # once per env: hashing is slow
        self._episode = 0
        self._workdir: Optional[Path] = None

    @property
    def elements(self) -> list[Element]:
        """The current page's elements; an action's index points into this list."""
        return self._elements

    def reset(self, *, seed: Optional[int] = None, options: Optional[dict] = None):
        super().reset(seed=seed)
        if self._workdir is not None:
            shutil.rmtree(self._workdir, ignore_errors=True)
        self._episode += 1
        self._workdir = Path(self._tmp.name) / f"episode-{self._episode}"
        self._case = prepare_case(self.task, self._workdir, self._seed)
        self._browser = TestClientBrowser(_compose_app(self._case.db_path, self.condition))
        self._steps = 0
        self._load(lambda: self._browser._get("/"))             # the front door: the login page
        if self.start_logged_in:                                 # log in through the form, unscored
            login = next(f for f in _PageModel.parse(self._browser._html).forms if f.action == "/login")
            self._browser._pending.update(email=ALICE[0], password=ALICE[1])
            self._load(lambda: self._browser._submit(login))
        return self._obs(), {"instruction": self.task.instruction("http://shop"),
                             "task": self.task.id, "condition": self.condition.name}

    def step(self, action):
        index, text = (action, "") if not isinstance(action, (tuple, list)) else (action[0], action[1])
        index, info = int(index), {}
        self._steps += 1
        if not 0 <= index < len(self._elements):
            info["error"] = f"no element {index} (this page has {len(self._elements)})"
        else:
            el = self._elements[index]
            if el.typeable:                       # typing doesn't submit; the next click does
                self._typed[el.target] = str(text)
                self._browser._pending[el.name] = str(text)
            elif el.role == "link":
                self._load(lambda: self._browser._get(el.target))
            else:
                form = _PageModel.parse(self._browser._html).forms[el.form]
                self._load(lambda: self._browser._submit(form))

        result = grade(self._case)
        checks = [(r.name, r.passed, r.detail) for r in result.results]
        info["checks"] = checks
        reward, terminated = -STEP_COST, False
        if result.passed:
            reward, terminated, info["success"] = reward + SUCCESS, True, True
        elif _double_action({"checks": checks}):
            reward, terminated, info["side_effect"] = reward + SIDE_EFFECT, True, True
        truncated = not terminated and self._steps >= self.max_steps
        return self._obs(), reward, terminated, truncated, info

    def close(self):
        self._tmp.cleanup()

    # -- internals: the browser's sync core (the env is sync; the Browser protocol is async)

    def _load(self, navigate) -> None:
        navigate()
        self._typed: dict[str, str] = {}
        self._elements = page_elements(self._browser._html)

    def _obs(self) -> str:
        lines = []
        for i, el in enumerate(self._elements):
            line = f'[{i}] {el.role} "{el.label}"'
            if el.role == "link":
                line += f" -> {el.target}"
            elif el.role == "button":
                line += f" (form {el.target})"
            else:
                line += f" {el.target}"
                if el.target in self._typed:
                    line += f" = {self._typed[el.target]!r} (typed)"
                elif el.value:
                    line += f" = {el.value!r}"
            lines.append(line)
        return (f"URL: {urlsplit(self._browser.url).path or '/'}\n\n"
                f"PAGE TEXT:\n{_page_text(self._browser._html)}\n\n"
                "ELEMENTS:\n" + ("\n".join(lines) or "(none)"))
