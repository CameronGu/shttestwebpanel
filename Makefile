VENV := .venv
PYTHON := $(VENV)/bin/python
PIP := $(VENV)/bin/pip
FLASK := $(PYTHON) -m flask
PYTEST := $(PYTHON) -m pytest

.PHONY: venv deps run test clean

venv:
	@python3 -m venv $(VENV)

deps: venv requirements.txt
	@$(PIP) install -r requirements.txt

run: deps
	@FLASK_DEBUG=1 FLASK_APP=app.py $(FLASK) run

test: deps
	@$(PYTEST)

test-verbose: deps
	@$(PYTEST) -vv -ra --durations=5 --maxfail=1

clean:
	@rm -rf $(VENV)
