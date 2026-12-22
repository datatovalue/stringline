# Core checks; CI runs the same `make check`.
# The shell flags live in SHELL because GNU Make 3.81 (macOS) ignores .SHELLFLAGS.
SHELL := /bin/bash -eu -o pipefail
BASE_REF ?= HEAD
# The example estate reads it from the environment, so no echoed command holds a URL it may hold.
export BASE_REF
STRINGLINE := uv run --python 3.12 --locked stringline
CORE_PYTHON := uv run --python 3.12 --locked python
# Estates run this checkout's CLI, not the release their Makefile pins.
ESTATE_STRINGLINE := uv run --python 3.12 --project $(CURDIR) --locked stringline

.PHONY: check install-ci unit example init conformance producer recipe observe-sqlmesh
check: unit example init conformance producer recipe observe-sqlmesh

install-ci:
	$(MAKE) -C examples/commerce install-ci STRINGLINE="$(ESTATE_STRINGLINE)"

# Fixture estates exercise their own review state.
unit: export SCHEMA_CHANGE_REVIEWED := 0
unit:
	uv run --python 3.12 --locked python -m unittest discover -s tests

conformance:
	uv run --python 3.12 --locked python conformance/test_runner.py
	uv run --python 3.12 --locked python conformance/run.py

# Copy the example as a standalone estate and use the selected snapshot as its HEAD.
define standalone_example
	history=$$($(CORE_PYTHON) -c 'from pathlib import Path; from stringline.cli import has_history; print(int(has_history(Path.cwd())))' 2>/dev/null) || \
		{ echo "SL-GIT-003 cannot read Git history" >&2; exit 1; }; \
	tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	cp -R examples/commerce "$$tmp/commerce"; \
	if [[ "$$history" == 1 ]]; then \
		if [[ "$(1)" =~ ^[0-9a-f]{40}$$ && "$(1)" == "$${STRINGLINE_PUSH_BEFORE:-}" ]]; then \
			base=$$(git rev-parse --verify "$(1)^{commit}" 2>/dev/null); \
		else base=$$(git merge-base -- HEAD "$(1)" 2>/dev/null); fi || \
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

recipe:
	$(call standalone_example,HEAD); \
	bash examples/contract-import/check.sh "$$tmp/commerce"

# Only this example's test installs SQLMesh, at the version its requirements pin.
observe-sqlmesh:
	STRINGLINE="$(ESTATE_STRINGLINE)" uv run --isolated --no-project --python 3.12 \
		--with-requirements examples/observe-sqlmesh/requirements.txt \
		python examples/observe-sqlmesh/test_observe_sqlmesh.py

# A fresh estate must pass its own `make check`; it has no Git history yet.
init:
	tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	$(STRINGLINE) init "$$tmp/estate"; \
	$(MAKE) -C "$$tmp/estate" check BASE_REF=HEAD STRINGLINE="$(ESTATE_STRINGLINE)"
