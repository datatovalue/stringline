- The `observe-sqlmesh` recipe also compares the descriptions a model has,
  `required` with its `not_null` audits, and `primaryKey` with its grain. A
  contract that differs now fails, with what to change. So does a served
  contract whose model is gone.
- `observe_sqlmesh.py --served-only` compares only the served models with
  their contracts: no contracts for sources, no
  snapshot and no lineage. The recipe also shows how to run the script from a
  pinned release instead of copying it.
