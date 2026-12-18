SHELL := /bin/bash -eu -o pipefail
Q := $(if $(filter 1,$(VERBOSE)),,@)
.PHONY: install install-vacuum install-cedar install-oasdiff
install: $(if $(wildcard services/*/openapi.yaml),install-vacuum install-oasdiff) $(if $(wildcard policies/*.cedar),install-cedar)
ifneq ($(strip $(wildcard semantic/*.ossie.yaml semantic/*.ontology.yaml semantic/*.mapping.yaml)),)
	$(Q)uv run --no-project --with-requirements "$(dir $(lastword $(MAKEFILE_LIST)))ossie-requirements.txt" python --version >/dev/null
endif
OASDIFF_VERSION := 1.43.0
CEDAR_VERSION := 4.15.0
CEDAR_DIR ?= $(HOME)/.local/bin
OASDIFF_DIR ?= $(HOME)/.local/bin
VACUUM_VERSION := 0.43.2
VACUUM_DIR ?= $(HOME)/.local/bin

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

# The release binary for this machine, checked against its pinned SHA-256, into VACUUM_DIR.
install-vacuum:
	$(Q)case "$$(uname -sm)" in \
		"Linux x86_64") target=linux_x86_64 sha=254ddc2bdf7a410d5db4956dcbba5c916bf14d6897d9788938de6d7ea2f8e2e9;; \
		"Linux aarch64") target=linux_arm64 sha=d78293cd4cc4a0aa63d3cb17ecb43b7d1c51870f880588206ed3f1c3c1711150;; \
		"Darwin arm64") target=darwin_arm64 sha=6d72c950fc2e66002b8c8d2ecd99e4cb65caf4a0abcd8c01ecc30b0fc8dac279;; \
		"Darwin x86_64") target=darwin_x86_64 sha=0ff41193a3da000c8e4fa8d77b8e0e1546e768265529c6836e28603e0c6c8b5a;; \
		*) echo "No vacuum $(VACUUM_VERSION) release binary for $$(uname -sm)" >&2; exit 1;; \
	esac; \
	scratch=$$(mktemp -d); trap 'rm -rf "$$scratch"' EXIT; \
	curl -fsSL -o "$$scratch/vacuum.tar.gz" \
		"https://github.com/daveshanley/vacuum/releases/download/v$(VACUUM_VERSION)/vacuum_$(VACUUM_VERSION)_$$target.tar.gz"; \
	echo "$$sha  $$scratch/vacuum.tar.gz" | shasum -a 256 -c - >/dev/null; \
	tar -xzf "$$scratch/vacuum.tar.gz" -C "$$scratch" vacuum; \
	mkdir -p "$(VACUUM_DIR)"; install -m 755 "$$scratch/vacuum" "$(VACUUM_DIR)/vacuum"
