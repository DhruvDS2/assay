# Recording-ready demo of the dashboard: http://localhost:4100
PY := $(if $(wildcard .venv/bin/python),.venv/bin/python,$(shell command -v python >/dev/null 2>&1 && echo python || echo python3))

.PHONY: demo demo-reset

# Reset to the starting state (one finished run, id 1), then serve on :4100.
demo:
	$(PY) -m bench.demo serve

# Back to the starting state: through the running server if it is up, else on disk.
demo-reset:
	@curl -fsS -o /dev/null http://localhost:4100/demo 2>/dev/null && echo "reset via http://localhost:4100/demo" || $(PY) -m bench.demo reset
