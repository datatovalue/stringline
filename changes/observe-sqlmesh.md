- **SQLMesh recipe.** `examples/observe-sqlmesh` keeps a SQLMesh project on
  BigQuery and an estate in step from `ESTATE_CHECKS`. It loads the project
  offline, writes each model's view, columns and partition to
  `observed/sqlmesh.json` and creates missing contracts. `--check` fails on a
  stale snapshot, a column or type difference, missing partition properties,
  and a served column whose lineage reaches a `direct` or unassessed source
  column without a `lineageWaiver`.
