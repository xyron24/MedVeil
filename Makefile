PYTHON := .venv/bin/python
PYTEST := .venv/bin/pytest
RUFF := .venv/bin/ruff
MEDVEIL := .venv/bin/medveil
DATA_DIR ?= ../data/coherent-clinical-data-csv

.PHONY: lint test test-slow adversarial demo-mini run-real verify-dateshift check-all

lint:
	$(RUFF) check src tests

test:
	$(PYTEST) -m "not slow" -v

test-slow:
	$(PYTEST) -m slow -v

adversarial:
	$(MEDVEIL) adversarial

demo-mini:
	$(MEDVEIL) demo-data --out ./out_demo_data --patients 60 --seed 42
	$(MEDVEIL) run --data-dir ./out_demo_data --out ./out_demo

run-real:
	$(MEDVEIL) run --data-dir $(DATA_DIR) --out ./out

verify-dateshift:
	$(MEDVEIL) verify-date-shift --data-dir $(DATA_DIR) --out ./out_verify

check-all: lint test adversarial
