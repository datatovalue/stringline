# Changelog

## 0.5.0 (2026-12-26)

New errors can turn an estate that passed 0.4 red, and stop `sync` in the
repositories linked to it. Follow the
[upgrade notes](docs/versioning.md#from-04-to-05).

- **Misspelt metric keys.** `stringline check` reports a metric extension key
  that looks like `executable`, `source_tables` or `date_field` and names the
  right spelling (`SL-SEM-006`). It is an error beside a reader key in the same
  extension and a warning on its own. There is no finding if the metric has the
  right key in any of its extensions.
- **Executable metrics** need a non-blank `description` (`SL-SEM-007`) and may
  not divide by a literal zero (`SL-SEM-004`).
- **Context pages** need a body or a frontmatter `description` (`SL-CTX-004`).
  A relative link whose target is missing or cannot be read gives a warning
  (`SL-CTX-005`).
- A metric without an owner gets a message with the key to fill in and the form
  of the ID (`SL-REF-002`).
- The tutorial shows the output of a first check without Git history, and links
  to the SQLMesh recipe.

## 0.4.1 (2026-12-25)

- **First primary key.** `stringline check --full` no longer reports a breaking
  change (`SL-EVO-012`) when a contract without a primary key gets one of
  several columns. Changing or removing a key is still a break. This comes with
  datacontract-cli 1.3.1, which also has security fixes.
- The upgrade notes from 0.3 say which contract changes the `observe-sqlmesh`
  recipe asks for need a review.
- The docs site builds with patched `css-what` and `domutils`.

## 0.4.0 (2026-12-25)

- **Metric SQL.** `stringline check` fails when an executable metric's SQL is
  outside the SQL an agent reader runs, reads a column that its contract does
  not declare or label, or uses a column whose type does not fit, such as `SUM`
  of a `STRING` (`SL-SEM-004`). The reference defines that SQL, conditions
  inside an aggregate included, and `conformance/metric-sql.json` holds cases
  that a reader can test its own parser against.
- **Dimensions.** `semanticType: dimension` on a contract's column declares
  what a reader may filter or split the table's executable metrics by. `check`
  warns about one that is not a `STRING`, `INT64`, `BOOL` or `DATE` column
  labelled `personalData: none` (`SL-SEM-005`).
- **SQLMesh recipe.** `examples/observe-sqlmesh` also compares the descriptions
  a model has, `required` with its `not_null` audits, and `primaryKey` with its
  grain. A contract that differs now fails, with what to change. So does a
  served contract whose model is gone.
- `observe_sqlmesh.py --served-only` compares only the served models with their
  contracts: no contracts for sources, no snapshot and no lineage. The recipe
  also shows how to run the script from a pinned release instead of copying it.
- **Changed context pages.** `check` notes a context page that differs from the
  merge base, with the metrics, contracts, events and other files that link to
  its concept (`SL-CTX-003`).

## 0.3.0 (2026-12-22)

- **Serving ceiling.** `serving` in `stringline.yaml` names the BigQuery
  datasets an agent reader serves from and `maxPersonalData`. Every column of
  a served contract needs an explicit `personalData` label at or below it, a
  served contract must declare all its columns, and each must be one flat
  scalar, as Refdesk's strict flat profile serves (`SL-SRV-002`). A table
  counts as served by its Ossie identifier, its
  `bigqueryProject`/`bigqueryDataset` custom properties or a BigQuery server,
  projects case aside. With `serving` set, a contract without an Ossie
  identifier or `bigqueryDataset` fails, and so does a contract or model a
  reader loads outside the layout Stringline checks or parses differently as
  YAML 1.1 (`SL-SRV-001`). Removing a served dataset or raising the ceiling
  needs `schema-change-reviewed` (`SL-EVO-014`).
- **Metric keys.** A top-level Ossie metric's `source_tables`, `executable` and
  `date_field` must resolve against the contracts: each source table is a
  contract's table, an executable metric reads one table, and `date_field` is a
  `DATE` column. Where the contract requires a partition filter, it is the
  partition column (`SL-SEM-003`).
- `partitionField`, `requirePartitionFilter`, `bigqueryProject` and
  `bigqueryDataset` are checked on contracts (`SL-CON-007`).
- **SQLMesh recipe.** `examples/observe-sqlmesh` keeps a SQLMesh project on
  BigQuery and an estate in step from `ESTATE_CHECKS`. It loads the project
  offline and writes each model's view, columns and partition to
  `observed/sqlmesh.json`. With `--domain` it also creates missing contracts.
  `--check` writes nothing and fails on a stale snapshot, an unknown or
  misdeclared model schema, a column or type difference and missing partition
  properties. A served column passes only when SQLMesh lineage shows it reads
  source columns labelled `none` or `indirect`, or nothing at all. Any other
  source fails unless the column carries a `lineageWaiver` with a reason. So
  does anything lineage may not see, such as an unknown function, an unexpanded
  `*`, a statement that may change the table or a query that differs in more
  than its literals across the run dates, stages and table states it samples.
- **Honest push check.** A push to `main` accepts review-class changes only
  when exactly one merged, same-repository pull request accounts for the whole
  push, it still has the `schema-change-reviewed` label, and its head carries
  the waiver status that adding the label recorded. Direct pushes,
  multi-commit rebases and failed GitHub lookups now fail on those changes
  instead of passing them as accepted notes.
- A push whose replaced commit is missing from the checkout fails instead of
  silently comparing with `HEAD`.
- When there may be nothing to compare (`SL-GIT-001`, `SL-GIT-002`,
  `SL-GIT-004`), the `check` summary says event compatibility is not confirmed
  instead of listing it as passed. `SL-GIT-002` no longer claims that nothing
  was compared: a base without a `stringline.yaml` can still hold declarations.
- Estates pick up the new workflow with `stringline init --update`.
- Include the release URL and failure reason when `stringline install-tools` cannot download a tool.
- Report every failed comparison in the breaking-change steps and every failed policy in the Cedar steps of `stringline check --full`.

## 0.2.0 (2026-12-19)

- `stringline init` scaffolds `org/`, `services/`, `events/` and
  `contracts/`. Estates can add the other layers as needed.
- Events can omit `x-event.concept`. A supplied concept is still checked,
  and every event still needs a producer.
- Accept hyphenated GitHub team slugs in group IDs and owner references.
- Require a non-empty string `type` in OKF context frontmatter (`SL-CTX-002`).
  When upgrading, choose a short type name such as `Business Concept` for
  pages that lack one.
- Use YAML 1.2 core scalar types and reject duplicate keys in schema-checked declarations.
  Write plain `true` or `false` for booleans and plain integers without separators, such as `1000`.
- `stringline check` enforces the same packaged schemas as `make check`, including for disabled sinks.
  Other disabled-sink findings such as missing payload files and unresolved references still warn.
- **Copy mappings.** Use a bare name for a same-name field copy. Mappings
  with `fields` can omit fixture pairs and derive their payload schema from
  the copied event properties or dataset columns.

- Require code owners for estate declarations and control files. Warn when a
  declaration's owner is absent from its review rule. Sync checks both against
  the pinned estate commit.
- After each push to a pull request, remove
  and re-add `schema-change-reviewed` to review the new commit. The commit
  status records who added the label. Fork pull requests run without a waiver.
- A push to `main` compares with the commit it replaced when that commit
  is available. If the base is `HEAD` and the estate is clean,
  `stringline check` reports `SL-GIT-004`.
- `stringline check` reports each change accepted by the
  `schema-change-reviewed` label as a note in text and JSON output.
- Removing an assessed column's personal-data label requires
  `schema-change-reviewed` (`SL-EVO-011`).
- `check --full` accepts a breaking dataset contract change with a higher major
  version and `schema-change-reviewed`. The same label allows removing a
  contract that was retired at the merge base.
- Sink payload schema diagnostics preserve the detail of changes that do not
  reference unsafe names, even when other changes in the same schema do.
- **Patterns on closed objects.** A property added to an object with
  `additionalProperties: false` needs the `schema-change-reviewed` label
  (`SL-EVO-002`) when a `patternProperties` pattern at the merge base matched
  its name, unless that pattern was `false` or the checker can establish that
  the property imposes no constraint beyond the matching patterns. Such a
  property could reject payloads that were valid before, and `check` passed
  it.
- **Property names that are no strings.** An unquoted key such as `true` under
  `properties` no longer stops the schema comparison; `SL-EVT-007` reports
  it, and every other change is still reported.

- **Producer tests.** Export working-tree event schemas with `stringline export`
  and validate emitted payloads against them. Linked manifests warn when they
  pin their own repository.
- **Dataset contracts.** Sync copies each used dataset's ODCS file to
  `stringline/contracts/` and reports version changes. Run `stringline sync`
  to upgrade a format-2 lock. Working-tree export also writes contracts.
- Add recipes for testing warehouse contracts, importing table schemas,
  building a contract catalog and capturing sink fixtures from adapters.

- Run `stringline init --update` with the new release to refresh managed files
  in an estate or linked repository. Review the diff before committing.
- Full estate checks fail on Makefile, skill or exact release pin drift and
  warn on workflow drift. A major.minor pin mismatch points to the update command.
- `stringline check --full` runs the core and external estate checks. Each
  successful step prints one line. Validator failures report `SL-TOOL-001`,
  and missing tools report `SL-TOOL-002`.
- Run `make install-ci` to install the pinned validators, including the
  SHA-256-verified Vacuum binary. Update references to `make semantic` in
  your own instructions. Keep estate-specific checks and settings in `estate.mk`.
- Install Cedar, oasdiff and Vacuum with `stringline install-tools`. Each
  release archive is verified against its SHA-256 pin before any binary is installed.
- Stringline, the datacontract CLI and the Ossie validator use fully version-pinned
  Python dependencies. New estates pin the PyPI release in `requirements-stringline.txt`.
- **Estate checks.** Drop the Roadie validator, Markdown lint and line cap
  for `AGENTS.md`, and `datacontract lint` from `make check`.

- Report malformed ODCS server entries at their field path. Set
  `STRINGLINE_DEBUG=1` to get tracebacks for unexpected failures.
- **CLI.** Remove `stringline selftest` in favor of the conformance suite
  and drop case folding and Unicode normalization for agent installation paths.
- Checking, indexing, exporting and syncing now keep the caller's working directory throughout the operation.
- Split estate validation into one module per declaration layer, preserving diagnostic order and export output.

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
