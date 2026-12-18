- `stringline check --full` runs the core and external estate checks. Each
  successful step prints one line. Validator failures report `SL-TOOL-001`,
  and missing tools report `SL-TOOL-002`.
- Copy the new Makefile into existing estates and run `make install-ci` to
  install the pinned validators, including the SHA-256-verified Vacuum binary.
  Refresh the skill with `stringline agents install --repo .` and update
  references to `make semantic` in your own instructions. Keep estate-specific
  checks and settings in `estate.mk`.
