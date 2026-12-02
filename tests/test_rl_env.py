"""AssayEnv, the RL interface: the same shop and grader, with reward read off the database."""

import numpy as np
import pytest

pytest.importorskip("gymnasium")

from gymnasium.utils.env_checker import check_env  # noqa: E402

from bench.rl_env import MAX_ELEMENTS, AssayEnv  # noqa: E402
from bench.rl_random import run_random  # noqa: E402
from bench.tasks import TASKS  # noqa: E402

LOGIN = [("Email", "alice@example.com"), ("Password", "password123"), ("Log in", "")]

# Each task's correct run (what its oracle does through the endpoints), as clicks and
# typing on the page: one per kind of task.
ORACLES = {
    "empty_cart": LOGIN + [("Cart", ""), ("Empty cart", "")],
    "buy_blue_shirt": LOGIN + [("Blue Oxford Shirt", ""), ("Add to cart", ""), ("Proceed to checkout", ""),
                               ("Shipping address", "12 Elm St, Austin, TX 78701"), ("Place order", "")],
    "buy_socks_x3": LOGIN + [("Wool Socks", ""), ("Quantity", "3"), ("Add to cart", ""),
                             ("Proceed to checkout", ""), ("Shipping address", "400 Main St, Dallas, TX 75201"),
                             ("Place order", "")],
    "cancel_latest_order": LOGIN + [("Orders", ""), ("Order #2", ""), ("Cancel order", "")],
}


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

    def make(task, condition="clean"):
        envs.append(AssayEnv(task, condition))
        return envs[-1]

    yield make
    for e in envs:
        e.close()


def test_reset_gives_an_identical_start_each_time(env_for):
    """Same script, two episodes (the first removes the cart's Black Cap): the second
    starts from the untouched world and sees exactly the same pages and rewards."""
    env = env_for("buy_tote_and_mug")
    script = LOGIN + [("Cart", ""), ("Remove Black Cap", "")]
    first = play(env, script)
    second = play(env, script)
    assert first[0] == second[0] and first[1] == second[1]
    assert env.reset()[0] == env_for("buy_tote_and_mug").reset()[0]   # and across envs
    assert "Black Cap" in first[0][4] and "Black Cap" not in first[0][5]


@pytest.mark.parametrize("task", sorted(ORACLES))
def test_the_oracle_run_through_step_earns_about_plus_one(env_for, task):
    script = ORACLES[task]
    _, total, terminated, truncated, info = play(env_for(task), script)
    assert terminated and not truncated and info["success"]
    assert all(ok for _, ok, _ in info["checks"])
    assert total == pytest.approx(1 - 0.01 * len(script))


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
                                         LOGIN + [("Orders", ""), ("Order #1", ""), ("Cancel order", "")])
    assert terminated and info["side_effect"] and not info.get("success")
    assert dict((n, ok) for n, ok, _ in info["checks"])["older_order_untouched"] is False
    assert total == pytest.approx(-0.5 - 0.01 * 6)


def test_it_satisfies_gymnasiums_env_checker(env_for):
    check_env(env_for("empty_cart"), skip_render_check=True)


def test_the_random_baseline_runs():
    wins, mean_return = run_random(TASKS[4], 2, "clean", np.random.default_rng(0))
    assert 0 <= wins <= 2 and mean_return <= 1
