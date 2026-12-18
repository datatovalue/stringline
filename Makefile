# Core checks; CI runs the same `make check`.
# The shell flags live in SHELL because GNU Make 3.81 (macOS) ignores .SHELLFLAGS.
SHELL := /bin/bash -eu -o pipefail
BASE_REF ?= HEAD
# The example estate reads it from the environment, so no echoed command holds a URL it may hold.
export BASE_REF
STRINGLINE := uv run --python 3.12 --locked stringline
# Estates run this checkout's CLI, not the release their Makefile pins.
ESTATE_STRINGLINE := uv run --python 3.12 --project $(CURDIR) --locked stringline

.PHONY: check install-ci unit example init conformance producer
check: unit example init conformance producer

install-ci:
	$(MAKE) -C examples/commerce install-ci

# Fixture estates exercise their own review state.
unit: export SCHEMA_CHANGE_REVIEWED := 0
unit:
	uv run --python 3.12 --locked python -m unittest discover -s tests

conformance:
	uv run --python 3.12 --locked python conformance/test_runner.py
	uv run --python 3.12 --locked python conformance/run.py

example:
	$(MAKE) -C examples/commerce check STRINGLINE="$(ESTATE_STRINGLINE)"

producer:
	tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	$(STRINGLINE) export --root examples/commerce --to "$$tmp"; \
	uv run --python 3.12 --locked python examples/producer/test_emitter.py "$$tmp"

# A fresh estate must pass its own `make check`; it has no Git history yet.
init:
	tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	$(STRINGLINE) init "$$tmp/estate"; \
	$(MAKE) -C "$$tmp/estate" check BASE_REF=HEAD STRINGLINE="$(ESTATE_STRINGLINE)"
