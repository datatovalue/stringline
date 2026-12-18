# Keep estate-specific settings and extra checks in estate.mk when replacing this file.
SHELL := /bin/bash -eu -o pipefail
-include estate.mk
.DEFAULT_GOAL := check
BASE_REF ?= HEAD
export BASE_REF
STRINGLINE_SOURCE ?= $(shell cat requirements-stringline.txt)
STRINGLINE ?= uvx --isolated --from "$(STRINGLINE_SOURCE)" stringline
UV_VERSION := @UV_VERSION@
VERBOSE ?=
Q := $(if $(filter 1,$(VERBOSE)),,@)
# Export optional schema and installation settings only when configured.
export CEDAR OASDIFF VACUUM DATACONTRACT OSSIE VERBOSE $(filter OSSIE_SCHEMA CEDAR_DIR OASDIFF_DIR VACUUM_DIR,$(.VARIABLES))

.PHONY: check index install-ci install-stringline $(ESTATE_CHECKS)
check:
	$(Q)$(STRINGLINE) check --full --base "$$BASE_REF"
ifneq ($(strip $(ESTATE_CHECKS)),)
	@$(MAKE) --no-print-directory $(ESTATE_CHECKS)
endif

index:
	@$(STRINGLINE) index --base "$$BASE_REF"

install-ci:
	$(Q)pipx install uv==$(UV_VERSION)
	$(Q)$(STRINGLINE) install-tools --estate

# Kept for estates with the existing workflow.
install-stringline:
	$(Q)uv tool install --force --from "$(STRINGLINE_SOURCE)" stringline
