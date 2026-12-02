"""
Compare agents in one run (`--agents`): one row per agent with honest totals, recovery
from real fault_fired data, double actions from side-effect checks, and cost metered
from the token usage each trial recorded (None when nothing was metered). Keyless: the
only LLM brain here talks to a fake client.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from bench.a2_measure import HardenedLLMPolicy
from bench.adapter import policy_run_fn
from bench.agent import LLMPolicy, TestClientBrowser, run
from bench.compare import compare, format_comparison, render_comparison, run_cost, trial_cost
from bench.env import prepare_case
from bench.eval import main as eval_main
from bench.hardened import HARDENED_MODELS
from bench.model import CheckResult, Grade
from bench.run import CLEAN, CellGrade, RunSummary, _compose_app
from bench.tasks import BUY_BLUE_SHIRT


def _load(path) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def _eval(argv) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = eval_main(argv)
    return code, out.getvalue()


# ----------------------------------------------------- a fake client that reports usage


def _reply(kind: str, target: str = ""):
    block = SimpleNamespace(type="tool_use", name="act",
                            input={"kind": kind, "target": target, "value": "", "note": kind})
    return SimpleNamespace(content=[block], usage=SimpleNamespace(input_tokens=100, output_tokens=20))


class FakeClient:
    """Replays scripted replies (the last one repeats), each with a usage object like the API's."""

    def __init__(self, replies):
        self._replies = list(replies)
        self.messages = self

    def create(self, **kwargs):
        return self._replies.pop(0) if len(self._replies) > 1 else self._replies[0]


SEEN_MODELS: list = []


def fake_llm_agent(model=None):
    """A `module:factory` entrypoint: records the model it was given, then drives an
    LLMPolicy (2 API calls: goto /cart, stop) against a fake client."""
    SEEN_MODELS.append(model)
    return policy_run_fn(lambda case: LLMPolicy(
        model=model or "claude-opus-4-8",
        client=FakeClient([_reply("goto", "/cart"), _reply("stop")])))


# ------------------------------------------------------------ oracle vs hardened, full


@pytest.fixture(scope="module")
def two_agents(tmp_path_factory):
    report = tmp_path_factory.mktemp("cmp") / "out.html"
    code, out = _eval(["--agents", "oracle,hardened", "--tasks", "buy_blue_shirt,empty_cart",
                       "--conditions", "full", "--trials", "1", "--report", str(report), "--json"])
    return code, json.loads(out), report


def test_one_row_per_agent_and_files_beside_the_report(two_agents):
    code, rows, report = two_agents
    assert code == 0                                        # no gate set, nothing skipped
    assert [r["agent"] for r in rows] == ["oracle", "hardened"]
    assert json.loads(report.with_name("out.compare.json").read_text()) == rows
    for agent in ("oracle", "hardened"):
        assert len(_load(report.with_name(f"out.{agent}.trace.jsonl"))) == 20   # 2 tasks x 10 x 1
    assert report.read_text().startswith("<!doctype html>")


def test_oracle_row_sweeps_the_full_matrix(two_agents):
    _, rows, report = two_agents
    oracle = rows[0]
    fired = sum(1 for t in _load(report.with_name("out.oracle.trace.jsonl")) if t["fault_fired"])
    assert fired > 0
    assert (oracle["planned"], oracle["attempted"], oracle["skipped"], oracle["passed"]) == (20, 20, 0, 20)
    assert (oracle["pass_rate"], oracle["pass_rate_attempted"]) == (1.0, 1.0)
    assert (oracle["reliable_cells"], oracle["cells"]) == (20, 20)
    assert (oracle["recovered"], oracle["fired"], oracle["recovery_rate"]) == (fired, fired, 1.0)
    assert oracle["double_actions"] == 0
    assert oracle["cost_usd"] is None                       # scripted: nothing metered
    assert oracle["gate_passed"] is True


def test_hardened_row_matches_its_own_trials(two_agents):
    _, rows, report = two_agents
    hardened, trials = rows[1], _load(report.with_name("out.hardened.trace.jsonl"))
    passed = sum(t["status"] == "passed" for t in trials)
    assert (hardened["planned"], hardened["attempted"], hardened["skipped"]) == (20, 20, 0)
    assert hardened["passed"] == passed < 20
    assert hardened["pass_rate"] == passed / 20
    assert hardened["reliable_cells"] == passed              # 1 trial per cell
    # Recovery comes from the trials where the fault really fired.
    per_fault: dict[str, list[int]] = {}
    for t in trials:
        if t["fault_fired"] is not None:
            got = per_fault.setdefault(t["condition"], [0, 0])
            if t["fault_fired"]:
                got[0] += t["status"] == "passed"
                got[1] += 1
    assert hardened["recovery"] == {c: {"recovered": r, "fired": f} for c, (r, f) in per_fault.items()}
    assert hardened["recovery"]["fault_session_expiry"] == {"recovered": 0, "fired": 1}
    assert hardened["fired"] == sum(f for _, f in per_fault.values())
    # Double actions = an extra or wrong state change. A failed exactly_one_new_order with
    # 0 orders is the agent doing nothing, so it must not count.
    def extra(n, ok, d):
        if ok:
            return False
        if n == "exactly_one_new_order":
            return int(d.split()[0]) >= 2
        return n == "no_new_orders" or n.endswith("_untouched")
    did_nothing = [t for t in trials
                   if any(n == "exactly_one_new_order" and not ok and d.startswith("0 new orders")
                          for n, ok, d in t["checks"])]
    assert did_nothing                                         # the case being guarded exists here
    assert hardened["double_actions"] == sum(any(extra(*c) for c in t["checks"]) for t in trials)
    assert all("usage" not in t for t in trials) and hardened["cost_usd"] is None


def test_gate_applies_per_agent():
    # hardened's built-in has no script for empty_cart, so it fails a 100% gate; oracle clears it.
    code, out = _eval(["--agents", "oracle,hardened", "--tasks", "empty_cart", "--conditions",
                       "clean", "--trials", "1", "--min-pass-rate", "1.0", "--json"])
    rows = json.loads(out)
    assert code == 1
    assert [r["gate_passed"] for r in rows] == [True, False]


def test_terminal_and_html_comparison(two_agents):
    _, rows, _ = two_agents
    text = format_comparison(rows)
    assert "oracle" in text and "hardened" in text and "not metered" in text
    assert "fault_session_expiry" in text                    # recovery per fault
    html = render_comparison(rows)
    assert html.startswith('<section class="card"') and html.endswith("</section>")
    assert 'class="table"' in html and 'class="num"' in html and "chip" in html
    assert "style=" not in html and not re.search(r"#[0-9a-fA-F]{3,8}\b", html)  # tokens only
    assert "not metered" in html


# --------------------------------------------------------------- crafted side effects


def _cg(trial: int, *checks: tuple) -> CellGrade:
    g = Grade("t", tuple(CheckResult(n, ok, d[0] if d else "") for n, ok, *d in checks))
    return CellGrade("t", "clean", trial, "passed" if g.passed else "failed", grade=g)


def test_a_failed_side_effect_check_counts_as_a_double_action():
    summary = RunSummary.from_cell_grades([
        _cg(0, ("correct_items", True),
            ("exactly_one_new_order", False, "2 new orders created (want exactly 1)")),   # twice
        _cg(5, ("correct_items", False),
            ("exactly_one_new_order", False, "0 new orders created (want exactly 1)")),   # did nothing
        _cg(1, ("cancelled", True), ("older_order_untouched", False)),
        _cg(2, ("correct_items", False), ("exactly_one_new_order", True)),   # wrong, not double
        _cg(3, ("cart_empty", True), ("no_new_orders", True)),
        CellGrade("t", "clean", 4, "skipped"),
    ])
    [row] = compare([("crafted", summary)])
    assert row["double_actions"] == 2                 # trials 0 and 1, not the 0-order trial 5
    assert (row["planned"], row["attempted"], row["skipped"], row["passed"]) == (6, 5, 1, 1)
    assert row["fired"] == 0 and row["recovery_rate"] is None


# ------------------------------------------------------------- @model + metered usage


def test_model_reaches_the_factory_and_usage_prices_each_trial(tmp_path):
    SEEN_MODELS.clear()
    report = tmp_path / "r.html"
    spec = "tests.test_compare:fake_llm_agent"
    code, out = _eval(["--agents", f"{spec}@claude-haiku-5-5,{spec}", "--tasks", "empty_cart",
                       "--conditions", "clean", "--trials", "1", "--report", str(report), "--json"])
    rows = json.loads(out)
    assert SEEN_MODELS == ["claude-haiku-5-5", None]
    assert [r["agent"] for r in rows] == [f"{spec}@claude-haiku-5-5", spec]

    [haiku] = _load(tmp_path / "r.tests.test_compare-fake_llm_agent-claude-haiku-5-5.trace.jsonl")
    [opus] = _load(tmp_path / "r.tests.test_compare-fake_llm_agent.trace.jsonl")
    assert haiku["usage"] == {"model": "claude-haiku-5-5", "input_tokens": 200, "output_tokens": 40,
                              "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
                              "calls": [[100, 20, 0, 0], [100, 20, 0, 0]]}
    assert opus["usage"]["model"] == "claude-opus-4-8"
    assert trial_cost(haiku) == pytest.approx((200 * 0.10 + 40 * 0.50) / 1e6)
    assert trial_cost(opus) == pytest.approx((200 * 5 + 40 * 25) / 1e6)
    assert [r["cost_usd"] for r in rows] == pytest.approx([trial_cost(haiku), trial_cost(opus)])
    assert run_cost([haiku, opus]) == pytest.approx(trial_cost(haiku) + trial_cost(opus))


def test_hardened_policy_exposes_its_brains_usage(seed, tmp_path):
    case = prepare_case(BUY_BLUE_SHIRT, tmp_path / "c", seed)
    policy = HardenedLLMPolicy(HARDENED_MODELS["buy_blue_shirt"], llm_model="claude-haiku-5-5",
                               client=FakeClient([_reply("stop")]))
    t = asyncio.run(run(case.task.instruction("http://shop"),
                        TestClientBrowser(_compose_app(case.db_path, CLEAN)), policy, max_steps=40))
    assert t.usage == policy.usage == {"model": "claude-haiku-5-5", "input_tokens": 100,
                                       "output_tokens": 20, "cache_read_input_tokens": 0,
                                       "cache_creation_input_tokens": 0, "calls": [[100, 20, 0, 0]]}
    assert t.trace()["usage"] == t.usage


def test_cached_tokens_are_priced_as_cache_reads_and_writes():
    rec = {"usage": {"model": "claude-opus-4-8", "input_tokens": 600, "output_tokens": 100,
                     "cache_read_input_tokens": 10_000, "cache_creation_input_tokens": 1_100}}
    assert trial_cost(rec) == pytest.approx((600 * 5 + 10_000 * 0.5 + 1_100 * 6.25 + 100 * 25) / 1e6)


def test_cost_is_none_when_nothing_was_metered():
    assert run_cost([]) is None
    assert run_cost([{"status": "passed", "checks": []}]) is None
    assert trial_cost({"status": "passed"}) is None
    unknown = {"usage": {"model": "some-unpriced-model", "input_tokens": 10, "output_tokens": 1}}
    known = {"usage": {"model": "claude-opus-4-8", "input_tokens": 10, "output_tokens": 1}}
    assert trial_cost(unknown) is None
    assert run_cost([known, unknown]) is None                # a partial sum would understate


# ------------------------------------------------------------ --agent stays unchanged


def test_single_agent_flag_is_unchanged(tmp_path):
    report = tmp_path / "r.html"
    code, out = _eval(["--agent", "oracle", "--tasks", "buy_blue_shirt", "--conditions", "clean",
                       "--trials", "1", "--report", str(report), "--json"])
    summary = json.loads(out)
    assert code == 0 and summary["agent"] == "oracle" and summary["passed"] == 1
    assert (tmp_path / "r.trace.jsonl").exists()
    assert not (tmp_path / "r.compare.json").exists()


def test_the_report_puts_the_comparison_above_the_first_agents_matrix(two_agents):
    _, rows, report = two_agents
    page = report.read_text()
    assert page.index('id="compare-title"') < page.index('class="drawer-host"')  # comparison, then matrix
    assert "oracle · full matrix" in page                                       # the first agent's matrix
    assert all(r["agent"] in page for r in rows)
