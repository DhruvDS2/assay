# RL interface: `AssayEnv`

`bench/rl_env.py` wraps one Assay task as a [Gymnasium](https://gymnasium.farama.org) environment.
An episode is one task on a fresh copy of the seeded shop database. The shop runs in-process
(Starlette's TestClient), so there's no network, no Solari and no API key, and an episode takes
milliseconds. Reward comes from the same SQL checks the grader uses. Nothing is judged from a
screenshot or the agent's own report.

```bash
pip install -e ".[rl]"
```

```python
from bench.rl_env import AssayEnv

env = AssayEnv("empty_cart", condition="clean")      # start_logged_in=False, max_steps=None
obs, info = env.reset()            # info["instruction"]: the goal in plain English
obs, reward, terminated, truncated, info = env.step((1, "alice@example.com"))
```

`task` is a task id or `Task` (the 10 in `bench/tasks.py`). `condition` is any of the 10 matrix
conditions: `clean`, the six UI mutations, and the three one-shot faults (`python -m bench eval
--help` lists them).

- **`start_logged_in=True`** logs in through the form during `reset()`, without scoring it. The
  episode then opens on the product list, so training spends its steps on the task, not the login
  form.
- **`max_steps`** defaults to the task's shortest correct path from the episode's start plus 5,
  and is never under 15. For example, `reorder_older_order` gets 20 steps from the login page and
  17 when starting logged in. Each task's shortest route is written out as page actions in
  `bench/paths.py`, and the tests play every route through the env. The live agents' runs use the
  same rule, counting one extra move for their opening `goto`.

## Observation

Text: the URL path, the page's visible text, and its elements numbered `[i]`. This is the same
compact format the LLM agent reads.

```
URL: /login

PAGE TEXT:
Log in · Assay Shop Assay Shop Log in Email Password Log in

ELEMENTS:
[0] link "Assay Shop" -> /
[1] textbox "Email" #email
[2] password "Password" #password
[3] button "Log in" (form /login)
```

Each element has a role (`link`, `button`, `textbox`, `spinbutton`, `password`, …), its visible
label, and its id: a link's href, a field's `#id`, or a button's form action. A field also shows
the value the page pre-fills (`= '1'`) or what the agent typed into it on this page
(`= 'alice@example.com' (typed)`). `env.elements` returns the same list as `Element` objects.

## Action

`(index, text)`, where `index` points into the current page's elements:

- **link**: follow it.
- **button**: submit its form, including whatever was typed into that form.
- **field**: type `text` into it. Typing doesn't submit anything; the next button click does.

`text` is ignored for links and buttons, and a bare `int` also works. The action space is
`Tuple(Discrete(64), Text(256))`. An index past the end of the page's elements is a no-op that
still costs a step (`info["error"]` says so).

## Reward and termination

| Event | Reward | Episode |
|---|---|---|
| every step | −0.01 | continues |
| every check passes | +1 | terminated (`info["success"]`) |
| a side-effect check fails: an extra order, the wrong record changed | −0.5 | terminated (`info["side_effect"]`) |
| `max_steps` reached | none | truncated |

Checks run after every step. `info["checks"]` is the list of named results
(`[(name, passed, detail), …]`), so a failure is explainable, not just counted. A side effect ends
the episode because it can't be undone: new orders count in any status, and a cancelled order
stays cancelled. "Side effect" means the same thing as the bench's double-action count
(`bench.compare`). `exactly_one_new_order` failing with zero orders is doing nothing, not a side
effect.

For calibration, a correct run earns about +1 (`1 − 0.01 × steps`) and doing nothing earns
−0.01 × `max_steps`. `tests/test_rl_env.py` checks both, on all 10 tasks, plus the −0.5 path,
identical resets, the logged-in start, and Gymnasium's own `check_env`.

`/categories` isn't linked from any page. `buy_cheapest_tee` tells the LLM agent to go there, but
in this env, where actions are element indices, the T-shirt category can only be inferred.

## Random baseline

```bash
python -m bench.rl_random --episodes 100 [--condition clean] [--seed 0] [--logged-in]
```

Each step picks one of the page's elements uniformly at random, and typing uses a random word from
the task's instruction, so the right email and password are reachable. Results on `clean`, 100
episodes per task, seed 0:

| Task | From the login page | `--logged-in` |
|---|---|---|
| buy_blue_shirt | 0% | 0% |
| buy_socks_x3 | 0% | 0% |
| buy_tote_and_mug | 0% | 0% |
| cancel_latest_order | 0% | 2% |
| empty_cart | 0% | 16% |
| cancel_order_with_mug | 0% | 2% |
| set_cart_quantity | 0% | 1% |
| buy_cheapest_tee | 0% | 0% |
| reorder_older_order | 0% | 0% |
| buy_within_budget | 0% | 0% |

From the login page, a random agent never gets in. Once past it, it only finishes the one- or
two-click tasks, and no purchase. That floor is what any learned policy has to beat.
