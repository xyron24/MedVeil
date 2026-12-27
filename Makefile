PYTHON := .venv/bin/python
PYTEST := .venv/bin/pytest
RUFF := .venv/bin/ruff
MEDVEIL := .venv/bin/medveil
DATA_DIR ?= ../data/coherent-clinical-data-csv

.PHONY: lint test test-slow run-real verify-dateshift

lint:
	$(RUFF) check src tests

test:
	$(PYTEST) -m "not slow" -v

test-slow:
	$(PYTEST) -m slow -v

run-real:
	$(MEDVEIL) run --data-dir $(DATA_DIR) --out ./out

verify-dateshift:
	$(MEDVEIL) verify-date-shift --data-dir $(DATA_DIR) --out ./out_verify
