- **Serving ceiling.** `serving` in `stringline.yaml` names the BigQuery
  datasets an agent reader serves from and `maxPersonalData`. Every column of
  a served contract needs an explicit `personalData` label at or below it, a
  served contract must declare all its columns, and each must be one flat
  scalar, as Refdesk's strict flat profile serves (`SL-SRV-002`). A table counts as served by its Ossie
  identifier, its `bigqueryProject`/`bigqueryDataset` custom properties or a
  BigQuery server, projects case aside. With `serving` set, a contract without
  an Ossie identifier or `bigqueryDataset` fails, and so does a contract or
  model a reader loads outside the layout Stringline checks or parses
  differently as YAML 1.1 (`SL-SRV-001`). Removing a served
  dataset or raising the ceiling needs `schema-change-reviewed` (`SL-EVO-014`).
- **Metric keys.** A top-level Ossie metric's `source_tables`, `executable` and
  `date_field` must resolve against the contracts: each source table is a
  contract's table, an executable metric reads one table, and `date_field` is a
  `DATE` column that matches a required partition filter (`SL-SEM-003`).
- `partitionField`, `requirePartitionFilter`, `bigqueryProject` and
  `bigqueryDataset` are checked on contracts (`SL-CON-007`).
