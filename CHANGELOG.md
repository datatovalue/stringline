# Changelog

## Unreleased

- Copy the new workflow and Makefile into existing estates, keeping the
  workflow's estate directory. After each push to a pull request, remove
  and re-add `schema-change-reviewed` to review the new commit. The commit
  status records who added the label. Fork pull requests run without a waiver.
- A push to `main` compares with the commit it replaced when that commit
  is available. If the base is `HEAD` and the estate is clean,
  `stringline check` reports `SL-GIT-004`.

- `stringline check` reports each change accepted by the
  `schema-change-reviewed` label as a note in text and JSON output.

## 0.1.0

The first public release.

- **An estate layout.** One Git repository declares owners, services and
  APIs, business context, an ontology, events, data contracts, metrics,
  analytics sinks and access policies.
- **`stringline check`.** Typed references, `CODEOWNERS`, example payloads,
  sink fixtures and schema changes against the merge base. It runs offline,
  and every finding has a stable code. Lowering a personal-data label needs
  the `schema-change-reviewed` label.
- **`make check`.** The same check plus each standard's own validator, for
  CI.
- **Linked repositories.** A code repository pins one estate commit, and
  `stringline sync` copies the event schemas it uses.
- **Coding agents.** `stringline agents install --repo .` adds a skill and
  an `AGENTS.md` block that tell agents to declare a data change first.
- **Ontology.** Apache Ossie ontology files define concept IDs and
  cross-namespace stubs; the `SL-ONT` rules check them and their mapping
  files.
- **Conformance suite.** `make conformance` runs the CLI cases. Set
  `STRINGLINE_CLI` to test another implementation.

Install it from Git:

```sh
uv tool install --from git+https://github.com/datatovalue/stringline@v0.1.0 stringline
```
