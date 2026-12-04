**Start:** `make demo`, then open http://localhost:4100/demo in a 1600×1000 window at 100% zoom. It logs you in and lands on Run #1's matrix with the drawer closed.
**Money moment (3–4s loop):** click the `buy_socks_x3` × `fault_500_after_commit` cell (`1/1` ⚡). The drawer slides in with ⚡ on "Place order" (the server answered 500 after the order had committed), then ✓ "checked /orders instead of re-ordering", then `exactly_one_new_order` ✓.
**Back to the first frame:** press Esc (or ✕), then move the cursor back where it started. The drawer closes and the page matches the starting frame.
**Poster:** the drawer open on that cell, with the matrix on the left and the ⚡ → ✓ timeline plus three passing checks on the right.
**Reset:** `make demo-reset` (or reload http://localhost:4100/demo).
