- **Upgrade to 0.5.0.** New errors can block `sync` and `sync --check`.
  [Upgrade the estate first](docs/versioning.md#upgrading-an-estate)
  and pin the corrected commit in linked repositories.
- **Metric checks.** A likely misspelling of `executable`, `source_tables`
  or `date_field` fails beside a reader key in the same extension and
  otherwise warns (`SL-SEM-006`). An exact key anywhere on the metric
  suppresses the suggestion for that key. Executable metrics need a
  non-blank description (`SL-SEM-007`) and must not divide by literal
  zero (`SL-SEM-004`). A missing or blank owner now names the key and
  the ID it takes (`SL-REF-002`).
- **Context pages.** Add a body or a frontmatter description
  (`SL-CTX-004`). Missing or inaccessible relative links only warn
  (`SL-CTX-005`).
