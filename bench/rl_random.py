"""
Random-agent baseline for AssayEnv: each step picks one of the current page's elements
uniformly; a field gets a random word from the task's instruction (so logging in is
possible, just unlikely). Prints the success rate per task.

    python -m bench.rl_random [--episodes 100] [--condition clean] [--seed 0] [--logged-in]
"""

from __future__ import annotations

import argparse

import numpy as np

from bench.rl_env import AssayEnv
from bench.tasks import TASKS


def run_random(task, episodes: int, condition: str, rng: np.random.Generator,
               logged_in: bool = False) -> tuple[int, float]:
    """(successes, mean return) over `episodes` random episodes of one task."""
    env = AssayEnv(task, condition, start_logged_in=logged_in)
    words = [w.strip(".,") for w in task.instruction("http://shop").split()]
    wins, total = 0, 0.0
    try:
        for _ in range(episodes):
            env.reset()
            done, info = False, {}
            while not done:
                index = int(rng.integers(len(env.elements))) if env.elements else 0
                _, reward, terminated, truncated, info = env.step((index, str(rng.choice(words))))
                total += reward
                done = terminated or truncated
            wins += bool(info.get("success"))
    finally:
        env.close()
    return wins, total / episodes


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m bench.rl_random", description=__doc__.split("\n\n")[0])
    ap.add_argument("--episodes", type=int, default=100)
    ap.add_argument("--condition", default="clean")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--logged-in", action="store_true", help="start each episode past the login form")
    args = ap.parse_args(argv)
    rng = np.random.default_rng(args.seed)
    print(f"random agent · {args.episodes} episodes per task · condition={args.condition}"
          + (" · logged in" if args.logged_in else ""))
    for task in TASKS:
        wins, mean_return = run_random(task, args.episodes, args.condition, rng, args.logged_in)
        print(f"{task.id:24s} success {wins:3d}/{args.episodes} ({wins / args.episodes:4.0%})  "
              f"mean return {mean_return:+.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
