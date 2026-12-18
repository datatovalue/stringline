# Core checks; CI runs the same `make check`.
# The shell flags live in SHELL because GNU Make 3.81 (macOS) ignores .SHELLFLAGS.
SHELL := /bin/bash -eu -o pipefail
BASE_REF ?= HEAD
# The example estate reads it from the environment, so no echoed command holds a URL it may hold.
export BASE_REF
JSONSCHEMA := uvx check-jsonschema@0.40.0
STRINGLINE := uv run --python 3.12 --locked stringline
CORE_PYTHON := uv run --python 3.12 --locked python
# Estates run this checkout's CLI, not the release their Makefile pins.
ESTATE_STRINGLINE := uv run --python 3.12 --project $(CURDIR) --locked stringline
META := src/stringline/data/meta

.PHONY: check install-ci unit selftest example init conformance producer
check: unit selftest example init conformance producer

install-ci:
	$(MAKE) -C examples/commerce install-ci

unit:
	uv run --python 3.12 --locked python -m unittest discover -s tests

conformance:
	uv run --python 3.12 --locked python conformance/test_runner.py
	uv run --python 3.12 --locked python conformance/run.py

# Negative fixtures must keep failing for their recorded reason.
selftest:
	$(STRINGLINE) selftest
	$(JSONSCHEMA) --check-metaschema $(META)/*.meta.schema.yaml
	@status=0; output=$$($(JSONSCHEMA) --schemafile $(META)/x-event.meta.schema.yaml tests/fixtures/meta/event.invalid.yaml 2>&1) || status=$$?; \
		test "$$status" -eq 1 && grep -F "event.invalid.yaml::\$$['x-event'].category" <<< "$$output";
	@status=0; output=$$($(JSONSCHEMA) --schemafile $(META)/sink.meta.schema.yaml tests/fixtures/meta/sink.invalid.yaml 2>&1) || status=$$?; \
		test "$$status" -eq 1 && grep -F '$$.name_transform' <<< "$$output";

# Copy the example as a standalone estate and use the selected snapshot as its HEAD.
define standalone_example
	history=$$($(CORE_PYTHON) -c 'from stringline.cli import has_history; print(int(has_history()))' 2>/dev/null) || \
		{ echo "SL-GIT-003 cannot read Git history" >&2; exit 1; }; \
	tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	cp -R examples/commerce "$$tmp/commerce"; \
	if [[ "$$history" == 1 ]]; then \
		base=$$(git merge-base -- HEAD "$(1)" 2>/dev/null) || \
			{ echo "cannot find the merge base of HEAD and BASE_REF" >&2; exit 1; }; \
		mkdir "$$tmp/base"; \
		if git cat-file -e "$$base:examples/commerce" 2>/dev/null; then \
			git archive "$$base:examples/commerce" | tar -xf - -C "$$tmp/base"; \
		fi; \
		unset $$(git rev-parse --local-env-vars); \
		git init -q --template= "$$tmp/base"; \
		git -C "$$tmp/base" add -f -A; \
		git -C "$$tmp/base" -c user.name=Example -c user.email=example@example.invalid -c commit.gpgsign=false \
			commit -q --allow-empty -m "Example at the merge base"; \
		mv "$$tmp/base/.git" "$$tmp/commerce/.git"; \
	elif [[ "$(1)" != HEAD ]]; then \
		echo "BASE_REF needs Git history" >&2; exit 1; \
	fi
endef

example:
	$(call standalone_example,$$BASE_REF); \
	$(MAKE_COMMAND) -C "$$tmp/commerce" check BASE_REF=HEAD STRINGLINE="$(ESTATE_STRINGLINE)"

producer:
	$(call standalone_example,HEAD); \
	$(STRINGLINE) export --root "$$tmp/commerce" --to "$$tmp/schemas"; \
	$(CORE_PYTHON) examples/producer/test_emitter.py "$$tmp/schemas"

# A fresh estate must pass its own `make check`; it has no Git history yet.
init:
	tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	$(STRINGLINE) init "$$tmp/estate"; \
	$(MAKE) -C "$$tmp/estate" check BASE_REF=HEAD STRINGLINE="$(ESTATE_STRINGLINE)"
