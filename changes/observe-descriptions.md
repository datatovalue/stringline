- The `observe-sqlmesh` recipe also compares descriptions, `required` with the
  model's `not_null` audits, and `primaryKey` with its grain. A contract that
  differs now fails, with what to change.
- `observe_sqlmesh.py --served-only` compares only the models in
  `serving.datasets` with their contracts: no contracts for sources, no
  snapshot and no lineage. The recipe also shows how to run the script from a
  pinned commit instead of copying it.
