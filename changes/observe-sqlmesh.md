- **SQLMesh recipe.** `examples/observe-sqlmesh` keeps a SQLMesh project on
  BigQuery and an estate in step from `ESTATE_CHECKS`. It loads the project
  offline, writes each model's view, columns and partition to
  `observed/sqlmesh.json` and creates missing contracts. `--check` fails on a
  stale snapshot, an unknown or misdeclared model schema, a column or type
  difference and missing partition properties. A served column passes only
  when SQLMesh lineage shows it reads source columns labelled `none` or
  `indirect`, or nothing at all. Anything lineage may not see, such as an
  unknown function, an unexpanded `*`, a statement beside the query or a query
  that renders differently per run, fails unless the column carries a
  `lineageWaiver`.
