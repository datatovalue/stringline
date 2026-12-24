- **Metric SQL.** `stringline check` fails when an executable metric's SQL is
  outside the SQL an agent reader runs, or reads a column that its contract
  does not declare or whose type does not fit, as `SUM` of a `STRING` (`SL-SEM-004`). The reference defines that SQL,
  conditions inside an aggregate included, and `conformance/metric-sql.json`
  holds cases that a reader can test its own parser against.
- **Dimensions.** `semanticType: dimension` on a contract's column declares
  what a reader may filter or split the table's executable metrics by. `check`
  warns about one that is not a `STRING`, `INT64`, `BOOL` or `DATE` column
  labelled `personalData: none` (`SL-SEM-005`).
