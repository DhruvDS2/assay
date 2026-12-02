"""AssayEnv, the RL interface: the same shop and grader, with reward read off the database."""

import numpy as np
import pytest

pytest.importorskip("gymnasium")

from gymnasium.utils.env_checker import check_env  # noqa: E402

from bench.paths import LOGIN, ROUTES, step_budget  # noqa: E402
from bench.rl_env import MAX_ELEMENTS, AssayEnv  # noqa: E402
from bench.rl_random import run_random  # noqa: E402
from bench.tasks import TASKS  # noqa: E402


def act(env, label, text=""):
    """Step on the first element whose visible label contains `label`."""
    index = next(i for i, e in enumerate(env.elements) if label.lower() in e.label.lower())
    return env.step((index, text))


def play(env, script):
    """Run a script from a fresh reset; (observations, total reward, last step's flags + info)."""
    obs, _ = env.reset()
    seen, total = [obs], 0.0
    for label, text in script:
        obs, reward, terminated, truncated, info = act(env, label, text)
        seen.append(obs)
        total += reward
    return seen, total, terminated, truncated, info


@pytest.fixture
def env_for():
    envs = []

    def make(task, condition="clean", **kw):
        envs.append(AssayEnv(task, condition, **kw))
        return envs[-1]

    yield make
    for e in envs:
        e.close()


def test_reset_gives_an_identical_start_each_time(env_for):
    """Same script, two episodes (the first removes the cart's Black Cap): the second
    starts from the untouched world and sees exactly the same pages and rewards."""
    env = env_for("buy_tote_and_mug")
    script = LOGIN + (("Cart", ""), ("Remove Black Cap", ""))
    first = play(env, script)
    second = play(env, script)
    assert first[0] == second[0] and first[1] == second[1]
    assert env.reset()[0] == env_for("buy_tote_and_mug").reset()[0]   # and across envs
    assert "Black Cap" in first[0][4] and "Black Cap" not in first[0][5]


@pytest.mark.parametrize("task", [t.id for t in TASKS])
def test_the_oracle_route_through_step_earns_about_plus_one(env_for, task):
    """Every task's shortest route (bench.paths) passes through the env, so the step
    budgets built from those routes are real paths."""
    script = ROUTES[task]
    _, total, terminated, truncated, info = play(env_for(task), script)
    assert terminated and not truncated and info["success"]
    assert all(ok for _, ok, _ in info["checks"])
    assert total == pytest.approx(1 - 0.01 * len(script))


def test_start_logged_in_opens_on_the_products_and_skips_the_login_moves(env_for):
    env = env_for("buy_tote_and_mug", start_logged_in=True)
    obs, _ = env.reset()
    assert obs.startswith("URL: /\n") and "Log out" in obs and env.reset()[0] == obs
    _, total, terminated, _, info = play(env, ROUTES["buy_tote_and_mug"][len(LOGIN):])
    assert terminated and info["success"]
    assert total == pytest.approx(1 - 0.01 * (len(ROUTES["buy_tote_and_mug"]) - len(LOGIN)))


def test_step_budgets_are_the_shortest_path_plus_five_never_under_15(env_for):
    assert step_budget("buy_tote_and_mug") == 1 + 12 + 5          # the LLM agent: goto first
    assert step_budget("reorder_older_order") == 1 + 15 + 5
    assert step_budget("empty_cart") == 15 and step_budget("a customer's task") == 15
    assert env_for("reorder_older_order").max_steps == 15 + 5     # RL: from the login page
    assert env_for("reorder_older_order", start_logged_in=True).max_steps == 12 + 5
    assert env_for("empty_cart", max_steps=7).max_steps == 7


@pytest.mark.parametrize("task", [t.id for t in TASKS])
def test_doing_nothing_earns_at_most_zero(env_for, task):
    env = env_for(task)
    env.reset()
    total, done = 0.0, False
    while not done:                                     # an index no page has: a no-op
        _, reward, terminated, truncated, info = env.step((MAX_ELEMENTS - 1, ""))
        total, done = total + reward, terminated or truncated
    assert truncated and not info.get("success") and total <= 0
    assert total == pytest.approx(-0.01 * env.max_steps)


def test_a_side_effect_ends_the_episode_with_the_penalty(env_for):
    """Cancelling the older order is irreversible: -0.5 now, and the named check says why."""
    _, total, terminated, _, info = play(env_for("cancel_latest_order"),
                                         LOGIN + (("Orders", ""), ("Order #1", ""), ("Cancel order", "")))
    assert terminated and info["side_effect"] and not info.get("success")
    assert dict((n, ok) for n, ok, _ in info["checks"])["older_order_untouched"] is False
    assert total == pytest.approx(-0.5 - 0.01 * 6)


def test_it_satisfies_gymnasiums_env_checker(env_for):
    check_env(env_for("empty_cart"), skip_render_check=True)


def test_the_random_baseline_runs():
    wins, mean_return = run_random(TASKS[4], 2, "clean", np.random.default_rng(0))
    assert 0 <= wins <= 2 and mean_return <= 1
