# Stringline estate checks; CI runs the same `make check`. Steps skip layers with no files yet.
# The shell flags live in SHELL because GNU Make 3.81 (macOS) ignores .SHELLFLAGS.
SHELL := /bin/bash -eu -o pipefail
# estate.mk, if the estate has one, holds its own settings and targets, so this file can be replaced on upgrade. It is
# read before the defaults below, so it may set any of them, such as STRINGLINE_SOURCE; `make check` also runs the
# targets it names in ESTATE_CHECKS. It runs in CI as this file does. init never writes it; stringline never reads it.
-include estate.mk
.DEFAULT_GOAL := check
BASE_REF ?= HEAD
# Recipes expand it in the shell, so an echoed recipe names the variable, never a URL it may hold.
export BASE_REF
CEDAR ?= cedar
OASDIFF ?= oasdiff
# Recipes run quietly; VERBOSE=1 echoes each command.
VERBOSE ?=
Q := $(if $(filter 1,$(VERBOSE)),,@)

# Pinned tools.
STRINGLINE_SOURCE ?= git+https://github.com/datatovalue/stringline@v@STRINGLINE_VERSION@
STRINGLINE ?= uvx --from $(STRINGLINE_SOURCE) stringline
UV_VERSION := 0.13.10
OASDIFF_VERSION := 1.43.0
CEDAR_VERSION := 4.15.0
CEDAR_DIR ?= $(HOME)/.local/bin
OASDIFF_DIR ?= $(HOME)/.local/bin
ROADIE := npx -y @roadiehq/backstage-entity-validator@0.7.0
VACUUM := npx -y @quobix/vacuum@0.43.2
JSONSCHEMA := uvx check-jsonschema@0.40.0
DATACONTRACT := uvx --from datacontract-cli@1.2.12 datacontract
MARKDOWNLINT := npx -y markdownlint-cli@0.50.1
# Ossie's validator's dependencies, pinned at or above what its script asks for.
OSSIE := uv run --no-project --with jsonschema==4.26.0 --with pyyaml==6.0.5 --with sqlglot==30.29.0 python

# `$(FILES) <globs>; (( $$# )) || exit 0` sets $$@ to the matching files, or skips the step.
# Every step skips dotfiles and dot-directories, as `stringline check` does.
FILES := shopt -s nullglob; shopt -u dotglob; set --
# `$(INSIDE)` then fails on a file of $$@ that resolves outside the estate, or to no file, before a tool reads it and
# prints what it holds.
INSIDE := root=$$(pwd -P); for file; do [[ $$(realpath "$$file" 2>/dev/null) == "$$root"/* ]] || \
    { echo "$$file resolves outside the estate or to no file; no check reads it" >&2; exit 1; }; done
# Breaking-change diffs start after the first commit. `$(HISTORY) || exit 0` skips a step outside Git
# or on an unborn branch when BASE_REF is HEAD, as `stringline check` does; anything else without
# readable history fails. Git also says "not a git repository" for a missing object store or an
# unreadable .git, so outside Git also means no Git variable is set and no .git exists here or above.
OUTSIDE_GIT := [[ -z "$${GIT_DIR+1}$${GIT_COMMON_DIR+1}$${GIT_OBJECT_DIRECTORY+1}$${GIT_WORK_TREE+1}" ]] && \
	dir=$$(pwd -P) && until [[ -e $$dir/.git || -L $$dir/.git || $$dir == / ]]; do dir=$$(dirname "$$dir"); done && \
	[[ ! -e $$dir/.git && ! -L $$dir/.git ]] && grep -q 'not a git repository (or any' <<< "$$(LC_ALL=C git rev-parse 2>&1)"
UNBORN := ref=$$(git symbolic-ref --quiet HEAD 2>/dev/null) && { git show-ref --verify --quiet "$$ref" 2>/dev/null; test $$? -eq 1; }
HISTORY := if git rev-parse --verify --quiet 'HEAD^{commit}' >/dev/null 2>&1; then true; \
	elif { $(OUTSIDE_GIT); } || { $(UNBORN); }; then \
		test "$$BASE_REF" = HEAD || { echo "BASE_REF needs Git history" >&2; exit 1; }; false; \
	else echo "cannot read Git history" >&2; exit 1; fi
# The commit a breaking-change diff starts from. Neither Git's own words nor BASE_REF are printed: either may hold a URL.
MERGE_BASE := if [[ "$$BASE_REF" =~ ^[0-9a-f]{40}$$ && "$$BASE_REF" == "$${STRINGLINE_PUSH_BEFORE:-}" ]]; then \
	base=$$(git rev-parse --verify "$$BASE_REF^{commit}" 2>/dev/null); \
	else base=$$(git merge-base HEAD "$$BASE_REF" 2>/dev/null); fi || \
	{ echo "cannot find the merge base of HEAD and BASE_REF" >&2; exit 1; }
# `$(call LISTED,<dir>)` sets listed to the files under dir at the merge base, one per line.
LISTED = listed=$$(git ls-tree -r --name-only "$$base" -- $(1) 2>/dev/null) || \
	{ echo "cannot list the files at the merge base" >&2; exit 1; }

.PHONY: check index install-ci install-stringline install-cedar install-oasdiff backstage openapi events contracts semantic policy stringline agent-map
check: backstage openapi events contracts semantic policy stringline agent-map
check: $(ESTATE_CHECKS)
.PHONY: $(ESTATE_CHECKS)

# Never echoed, so stdout stays JSON.
index:
	@$(STRINGLINE) index --base "$$BASE_REF"

install-ci:
	$(Q)pipx install uv==$(UV_VERSION)
	$(Q)$(FILES) services/*/openapi.yaml; (( $$# )) || exit 0; $(MAKE) install-oasdiff
	$(Q)$(FILES) policies/*.cedar; (( $$# )) || exit 0; $(MAKE) install-cedar
	$(Q)$(FILES) semantic/*.{ossie,ontology,mapping}.yaml; (( $$# )) || exit 0; $(OSSIE) --version >/dev/null; $(JSONSCHEMA) --version >/dev/null

# Installs the pinned core as a uv tool; then run checks with STRINGLINE="$$(uv tool dir --bin)/stringline".
install-stringline:
	$(Q)uv tool install --force --from "$(STRINGLINE_SOURCE)" stringline

# The release binary for this machine, checked against its pinned SHA-256, into CEDAR_DIR.
install-cedar:
	$(Q)case "$$(uname -sm)" in \
		"Linux x86_64") target=x86_64-unknown-linux-gnu sha=befc810b9527bfd97813bf061c45958dccf2ce6c8496ad725eab14a472c30a3c;; \
		"Linux aarch64") target=aarch64-unknown-linux-gnu sha=0ded3c89d48ce36fa2f5de7059bba7cc0da7c9515ec2fa4ac40f22ba4fc96cc4;; \
		"Darwin arm64") target=aarch64-apple-darwin sha=bc21bec866f6ed91392ee0642f7834db98417e0d5b96149b320e5e4aa9880282;; \
		"Darwin x86_64") target=x86_64-apple-darwin sha=c5fb119b3c24f374c7748ef817e453324851e81093bc9410148c299ca8a48ae1;; \
		*) echo "No Cedar $(CEDAR_VERSION) release binary for $$(uname -sm); use cargo install cedar-policy-cli" >&2; exit 1;; \
	esac; \
	scratch=$$(mktemp -d); trap 'rm -rf "$$scratch"' EXIT; \
	curl -fsSL -o "$$scratch/cedar.tar.xz" \
		"https://github.com/cedar-policy/cedar/releases/download/cedar-policy-cli-v$(CEDAR_VERSION)/cedar-policy-cli-$$target.tar.xz"; \
	echo "$$sha  $$scratch/cedar.tar.xz" | shasum -a 256 -c - >/dev/null; \
	tar -xJf "$$scratch/cedar.tar.xz" -C "$$scratch"; \
	mkdir -p "$(CEDAR_DIR)"; install -m 755 "$$scratch/cedar-policy-cli-$$target/cedar" "$(CEDAR_DIR)/cedar"

# The release binary for this machine, checked against its pinned SHA-256, into OASDIFF_DIR.
install-oasdiff:
	$(Q)case "$$(uname -sm)" in \
		"Linux x86_64") target=linux_amd64 sha=bbea2c3c731e5f68fca65d459a239cc8cd55b2e9a0b67322c001c0c2d1ffb4c5;; \
		"Linux aarch64") target=linux_arm64 sha=486ec62e9bbd2c8e4f4223c873f5bac8348440bfb25e8c0b3cb8046e25745817;; \
		Darwin*) target=darwin_all sha=fa712c8034ed9acef1c38c14210369e1e5713ba7d9baadc2a94bf95a99973455;; \
		*) echo "No oasdiff $(OASDIFF_VERSION) release binary for $$(uname -sm); use go install github.com/oasdiff/oasdiff@v$(OASDIFF_VERSION)" >&2; exit 1;; \
	esac; \
	scratch=$$(mktemp -d); trap 'rm -rf "$$scratch"' EXIT; \
	curl -fsSL -o "$$scratch/oasdiff.tar.gz" \
		"https://github.com/oasdiff/oasdiff/releases/download/v$(OASDIFF_VERSION)/oasdiff_$(OASDIFF_VERSION)_$$target.tar.gz"; \
	echo "$$sha  $$scratch/oasdiff.tar.gz" | shasum -a 256 -c - >/dev/null; \
	tar -xzf "$$scratch/oasdiff.tar.gz" -C "$$scratch" oasdiff; \
	mkdir -p "$(OASDIFF_DIR)"; install -m 755 "$$scratch/oasdiff" "$(OASDIFF_DIR)/oasdiff"

backstage:
	$(Q)$(FILES) org/*.yaml services/*/catalog-info.yaml; $(INSIDE); (( $$# )) || exit 0; $(ROADIE) "$$@"

# Vacuum's recommended rules, less those that contradict Stringline's conventions.
openapi:
	$(Q)$(FILES) services/*/openapi.yaml; $(INSIDE); (( $$# )) || exit 0; data=$$($(STRINGLINE) data-dir); \
	$(VACUUM) lint -d -b -r "$$data/vacuum.ruleset.yaml" "$$@"
	$(Q)$(HISTORY) || exit 0; $(MERGE_BASE); $(call LISTED,services); \
	while IFS= read -r file; do \
		case "$$file" in */.*) ;; */openapi.yaml) \
			test -f "$$file" || { echo "Removed API: $$file"; exit 1; }; \
			"$(OASDIFF)" breaking "$$base:./$$file" "$$file" --fail-on WARN --allow-external-refs=false --fetch=false;; esac; \
	done <<< "$$listed"

# stringline check validates CloudEvents fixtures and event and sink fixtures against their schemas, printing no
# payload value. events/_shared/ holds $ref targets, not events.
events:
	$(Q)$(FILES) events/*.schema.yaml events/*/*.schema.yaml sinks/schemas/*.schema.yaml sinks/*.yaml; \
	$(INSIDE); (( $$# )) || exit 0; data=$$($(STRINGLINE) data-dir); \
	$(FILES) events/*.schema.yaml events/*/*.schema.yaml sinks/schemas/*.schema.yaml; if (( $$# )); then \
		$(JSONSCHEMA) --check-metaschema "$$@"; fi; \
	$(FILES) events/*/*.schema.yaml; for file; do shift; [[ $$file == events/_shared/* ]] || set -- "$$@" "$$file"; done; \
	if (( $$# )); then $(JSONSCHEMA) --schemafile "$$data/meta/x-event.meta.schema.yaml" "$$@"; fi; \
	$(FILES) sinks/*.yaml; if (( $$# )); then \
		$(JSONSCHEMA) --schemafile "$$data/meta/sink.meta.schema.yaml" "$$@"; fi

contracts:
	$(Q)$(FILES) contracts/*/*.odcs.yaml; $(INSIDE); (( $$# )) || exit 0; data=$$($(STRINGLINE) data-dir); \
	for file; do $(DATACONTRACT) lint "$$file"; done; \
	$(JSONSCHEMA) --schemafile "$$data/vendor/odcs-v3.2.0.json" "$$@"
	$(Q)$(HISTORY) || exit 0; $(MERGE_BASE); $(call LISTED,contracts); \
	scratch=$$(mktemp -d .contract-diff.XXXXXXXX); trap 'rm -rf "$$scratch"' EXIT; \
	while IFS= read -r file; do \
		case "$$file" in */.*) ;; *.odcs.yaml) \
			test -f "$$file" || { echo "Removed contract: $$file"; exit 1; }; \
			git show "$$base:./$$file" 2>/dev/null > "$$scratch/base.odcs.yaml" || \
				{ echo "cannot read $$file at the merge base" >&2; exit 1; }; \
			$(DATACONTRACT) breaking --no-inline-references "$$scratch/base.odcs.yaml" "$$file";; esac; \
	done <<< "$$listed"

# Ossie's validator, vendored in the package as in its repository, so it finds its loader and schema; it writes no
# bytecode there. python runs it, since uv runs no script inside its cache, where uvx installs the package.
semantic:
	$(Q)if [[ -e semantic || -L semantic ]]; then [[ -d semantic && -r semantic && -x semantic ]] || \
		{ echo "cannot list semantic/" >&2; exit 1; }; \
		(set -- semantic; $(INSIDE)); fi; \
	$(FILES) semantic/*.{ossie,ontology,mapping}.yaml; $(INSIDE); (( $$# )) || exit 0; data=$$($(STRINGLINE) data-dir); \
	$(FILES) semantic/*.ossie.yaml; if (( $$# )); then \
		$(JSONSCHEMA) --schemafile "$$data/vendor/ossie/core-spec/ossie-schema.json" "$$@"; \
		PYTHONDONTWRITEBYTECODE=1 $(OSSIE) "$$data/vendor/ossie/validation/validate.py" "$$@" --report; fi; \
	$(FILES) semantic/*.ontology.yaml; if (( $$# )); then \
		PYTHONDONTWRITEBYTECODE=1 $(OSSIE) "$$data/vendor/ossie/validation/validate.py" --schema "$$data/vendor/ossie/ontology/ontology.json" "$$@"; fi; \
	$(FILES) semantic/*.mapping.yaml; if (( $$# )); then \
		PYTHONDONTWRITEBYTECODE=1 $(OSSIE) "$$data/vendor/ossie/validation/validate.py" --schema "$$data/vendor/ossie/ontology/mapping.json" "$$@"; fi

# Policies need Cedar; only CEDAR=false skips them.
policy:
	$(Q)$(FILES) policies/*.cedar; $(INSIDE); (( $$# )) || exit 0; \
	if [[ "$(CEDAR)" == false ]]; then echo "NOT RUN: Cedar validation is off (CEDAR=false)"; exit 0; fi; \
	command -v "$(CEDAR)" >/dev/null || \
		{ echo "$(CEDAR) not found: run make install-cedar, or set CEDAR=false to skip policy validation" >&2; exit 1; }; \
	(set -- policies/schema.cedarschema; $(INSIDE)); \
	for file; do \
		"$(CEDAR)" validate --schema policies/schema.cedarschema --policies "$$file"; \
		"$(CEDAR)" format --check --policies "$$file" >/dev/null || \
			{ echo "$$file is not in Cedar's format; run $(CEDAR) format --write --policies $$file" >&2; exit 1; }; \
	done

stringline:
	$(Q)$(STRINGLINE) check --base "$$BASE_REF"

agent-map:
	$(Q)set -- AGENTS.md; $(INSIDE); $(MARKDOWNLINT) "$$@"
	$(Q)test "$$(wc -l < AGENTS.md)" -le 60 || { echo "AGENTS.md has more than 60 lines" >&2; exit 1; }
	$(Q)$(STRINGLINE) agents install --repo . --check
