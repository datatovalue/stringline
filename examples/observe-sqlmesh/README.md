# Observe a SQLMesh project

`observe_sqlmesh.py` keeps a SQLMesh project on BigQuery and a Stringline
estate in step. It is a recipe, not part of the CLI. Run it in the SQLMesh
project's own environment, from a pinned Stringline release so there is no copy
to maintain. In a uv project, from the SQLMesh project's folder:

```sh
OBSERVE=https://raw.githubusercontent.com/datatovalue/stringline/v0.4.0/examples/observe-sqlmesh/observe_sqlmesh.py
uv run --frozen "$OBSERVE" --estate path/to/estate --domain commerce .   # write
uv run --frozen "$OBSERVE" --estate path/to/estate --check .             # CI
```

Pin a release tag, never a branch: `uv` downloads and runs what the URL
serves. Stringline's release tags cannot be moved or deleted. The script is in
releases from 0.3.0; the options below need 0.4.0. If its path ever changes,
the upgrade notes in [versioning](../../docs/versioning.md) say so. `--frozen`
installs exactly what `uv.lock` holds. Prefer it to `--locked`, which also
fails when someone's own uv settings, such as `exclude-newer`, differ from
those the lockfile was made with. Or save the script in the estate as
`scripts/observe_sqlmesh.py` and run that copy.

There are two scopes:

| | Default | `--served-only` |
| --- | --- | --- |
| Models | all | those served (see Served lineage below) |
| Contracts needed | every model and every source of a served column | the served models |
| Columns, types, descriptions, required, primary key, partition | yes | yes |
| Served contracts whose model is gone | yes | yes |
| Snapshot `observed/sqlmesh.json` | yes | no |
| Lineage of served columns to labelled sources | yes | **no** |

`--served-only` is the small start: it keeps what agents read true to what
SQLMesh builds and asks nothing about sources. It cannot tell whether a
column labelled `none` is built from an email address, so there a
`personalData` label is only as good as its reviewer, and each run says so.

It loads the project with `sqlmesh.Context` and no warehouse connection:
every gateway's connection is swapped for an in-memory DuckDB whose catalog
is that gateway's default project, as SQLMesh's own unit tests do. SQLMesh
builds every gateway while loading, so each gateway's connection must name
its project (`project` for BigQuery). SQLMesh's cache goes to a temporary
folder, so the checkout stays untouched.

## What it does

A model is any SQLMesh model that SQLMesh builds: external and embedded models
have no view of their own. Its contract is the one an agent reader places at
the model's view (see [Serving](../../docs/reference.md#serving)): the Ossie
`source.identifier` of the contract's dataset if it has one, else
`bigqueryProject` and `bigqueryDataset` with its physical name. The project
matches case aside; the dataset and table match as spelled. ODCS `servers`
make a table served but place nothing, and a contract with `bigqueryDataset`
but no `bigqueryProject` places nothing either, since a reader would look for
it in its own default project. When a contract misses a view only by case or
because it names no project, the failure says which contract and what to
change.

- **Snapshot.** It writes `observed/sqlmesh.json`: each model's view as
  `project.dataset.table`, its column names, types and descriptions, its grain,
  its partition column and which columns a `not_null` audit covers. A model
  without `columns (...)` gets the types SQLMesh infers, marked
  `"columnsDeclared": false`. `--check` fails when the regenerated snapshot
  differs from the committed one.
- **Schema.** A model whose columns or column types SQLMesh cannot tell (a
  `SELECT *` from an undeclared table, say) fails, and gets no contract,
  until `columns (...)` or the source's columns in `external_models.yaml`
  declare them. A model's declared `columns (...)` must match the names its
  query selects, in the same order: SQLMesh names the query's columns by
  position, so a reordered list would serve one column under another's name.
- **Columns.** A contract must declare exactly the model's columns, with the
  same types and no column twice, case aside. Types compare as BigQuery types,
  so `INTEGER` matches `INT64`. For a missing column it prints the block to
  paste. It never rewrites an existing contract.
- **Descriptions.** Where a model has a description, its contract's
  `description.purpose` must say the same, and so must each column's
  `description`; line breaks and spacing do not count. The failure prints the
  line to paste. A model or column without a description is not compared, so
  the contract may add one, and neither is a field nested in a column. SQLMesh
  takes a comment beside a column in the query as its description when the
  model has no `column_descriptions`.
- **Required columns.** A column is `required: true` exactly when a `not_null`
  audit covers it. An audit with a `condition`, a skipped one and one that
  does not block, as `not_null_non_blocking`, let a null through, so they do
  not count. SQLMesh audits an incremental model over the interval of each
  run, so it never sees a row whose time column itself is null.
- **Primary key.** The columns with `primaryKey: true` must be one of the
  model's grains, or the `unique_key` of an `INCREMENTAL_BY_UNIQUE_KEY` model
  without a grain. A model with neither may have no primary key in its
  contract. A grain with an expression in it is not compared. SQLMesh does not
  test a grain; add a `unique_combination_of_columns` audit for that.
- **Models that are gone.** A served contract fails when no model builds its
  table, as after a rename: an agent would be offered a table that no longer
  exists. This holds for datasets in which the project builds a view. A table
  something else builds there passes once `external_models.yaml` declares it.
  To drop a served model, mark its contract `retired` in one change, then
  remove the model, the contract and its Ossie dataset together in the next.
- **Missing contracts.** Without `--check`, it creates
  `contracts/<domain>/<table>.odcs.yaml` for a model with no contract: its
  columns, types, descriptions, required columns, primary key and coordinates,
  and no `personalData` label.
  `stringline check` fails on a served contract until someone labels each
  column. `--owner` sets the owner group; it defaults to the domain.
- **Partitions.** Views carry no partitioning metadata, so a partitioned
  model's contract must declare `partitionField` as the model's partition
  column and `requirePartitionFilter: true`. SQLMesh partitions an
  `INCREMENTAL_BY_TIME_RANGE` model by its time column.
- **Served lineage.** A model is served when its contract's place,
  `bigqueryProject` and `bigqueryDataset`, or a BigQuery server lands in
  `serving.datasets` from `stringline.yaml`. A served model must declare
  `columns (...)`. For each of its columns the script follows SQLMesh column
  lineage through every SQL model to the source columns: external models,
  seeds and tables SQLMesh does not define. A served seed is its own source,
  checked against its own contract. The column passes only when lineage shows
  where every part of it comes from, and each source column has a contract
  that labels it `none` or `indirect`, nested properties included. Anything
  else fails unless the column carries a waiver: a `direct` or unassessed
  source column, a source no contract places, and everything lineage cannot
  resolve.

### Unresolved by design

The script guards against an honest mistake, not against someone hiding a
read on purpose. Where lineage may not show what a column holds, it reports
the column as unresolved rather than guess, broadly and on the safe side.
Each finding names the model and says what to change, and a waiver accepts
it.

- A column lineage cannot place in one table.
- A function of no argument, even beside columns lineage follows:
  `SESSION_USER()` returns the email of whoever runs the query. The current
  date and time, `RAND()`, `GENERATE_UUID()`, `PI()` and an empty array or
  struct pass.
- A function sqlglot does not know as a BigQuery built-in, which includes
  every routine in a dataset or project, quoted or not
  (`commerce.lookup_email(order_id)`): a routine may read any table. Inline
  it or waive it.
- A whole-row reference (`TO_JSON_STRING(o)`, `ANY_VALUE(o).email`,
  `ARRAY_AGG(o ORDER BY ...)[OFFSET(0)]`, `UNNEST([o])`), a named window
  (`OVER w` with `WINDOW w AS (...)`) and a set operation `BY NAME`, which
  lineage follows by position. Lineage stops at an `UNNEST` or `PIVOT` and
  follows only the columns in it, so the script reads those too. It reads a
  `PIVOT` whole: one aggregate it cannot trace makes every column of that
  `PIVOT` unresolved.
- An `UNNEST` of a query (`UNNEST(ARRAY(SELECT ...))`), whose tables lineage
  can mistake for a CTE of the same name around it. Move the query into a CTE
  and join it.
- A `*` that SQLMesh could not expand because it does not know the source's
  columns. Lineage counts it as one column, so a `UNION` can pair the wrong
  columns. Declare the source's columns in `external_models.yaml`.
- A Python model, a managed SCD column (`valid_from`, `valid_to`), and a
  model that reads its own earlier rows.
- A model of a kind other than `VIEW`, `FULL`, `EMBEDDED`,
  `INCREMENTAL_BY_TIME_RANGE`, `INCREMENTAL_BY_UNIQUE_KEY`,
  `INCREMENTAL_BY_PARTITION`, `INCREMENTAL_UNMANAGED`, `SCD_TYPE_2_BY_TIME`
  and `SCD_TYPE_2_BY_COLUMN`, and one with a custom `when_matched` merge.
- A model with a pre-statement, post-statement or `on_virtual_update`
  statement, seeds included, since it can change the table after the query
  wrote it. Only statements that write no table pass: `@DEF`, `DECLARE`,
  `SET`, `CREATE TEMP FUNCTION` and `GRANT`.
- A query whose columns or tables depend on when or how it runs. Lineage
  reads the query rendered for 1970 while loading. The script renders it
  again for a day in 2000, for a 31-day run in January 2100 executed on
  1 February once the table exists (`snapshot_table_exists`), and for a day in
  2100 while creating the table, and fails a model whose renders differ
  beyond their literals. A `@start_ds` and `@end_ds` date filter only
  changes literals, so it passes.

Ordinary expressions pass when the columns they read do: date arithmetic and
date parts (`DATE_TRUNC(d, WEEK(MONDAY))`, `DATE_DIFF`, `EXTRACT`,
`DATE_SUB(CURRENT_DATE(), INTERVAL 7 DAY)`), `IF`, `CASE`, `COALESCE`,
`SAFE_DIVIDE`, `COUNT(*) OVER ()`,
`ROW_NUMBER() OVER (PARTITION BY ... ORDER BY ...)` and
`UNNEST(GENERATE_DATE_ARRAY(...))`. sqlglot does not know every BigQuery
built-in, though, so these still need a waiver: geography functions (`ST_*`,
`S2_*`), `IEEE_DIVIDE`, `DATE_BUCKET`, `ARRAY_INCLUDES`, `ERROR`,
`HLL_COUNT.*`, `AEAD.*`, `KEYS.*`, `DETERMINISTIC_ENCRYPT`, `ML.*`, and the
`NET.*` functions other than `NET.HOST`.

### Lineage waivers

A waiver is the `lineageWaiver` custom property on the served column, with
the reviewed reason as its value:

```yaml
- name: customer_key
  physicalType: STRING
  customProperties:
    - {property: personalData, value: indirect}
    - {property: lineageWaiver, value: "A SHA-256 hash of the email, served as a pseudonymous key. Reviewed by commerce, 2026-12-22."}
```

A waiver covers every lineage finding of its column, including sources a later
change adds, so each run prints the findings it waives as notes. A waiver with
no reason fails, and so does one that waives nothing. It is reviewed like the
rest of the contract, by the contract's code owners.

## Wire it into an estate

When the estate and the SQLMesh project share a repository, one pull request
changes both, so only the script needs a pin. Add this to `estate.mk`, with
the path to your project:

```make
OBSERVE_SQLMESH := https://raw.githubusercontent.com/datatovalue/stringline/v0.4.0/examples/observe-sqlmesh/observe_sqlmesh.py
ESTATE_CHECKS += observe-sqlmesh
observe-sqlmesh:
	cd ../sqlmesh && uv run --frozen "$(OBSERVE_SQLMESH)" --estate "$(CURDIR)" --check --served-only .
```

Once the sources have contracts, run it without `--check` and
`--served-only`, commit the snapshot it writes, and drop `--served-only` here.

When SQLMesh lives in another repository, the estate pins that repository at a
commit and checks a fresh checkout of it each run, so no model, macro or
`.env` file left by an earlier pin or a local edit is read. Add this to
`estate.mk`. The runner needs read access to the SQLMesh repository, and the
last line runs the script in that project's environment; this one assumes a uv
project.

```make
SQLMESH_REPO := https://github.com/acme/warehouse.git
SQLMESH_SHA := 0123456789abcdef0123456789abcdef01234567
ESTATE_CHECKS += observe-sqlmesh
observe-sqlmesh:
	set -e; estate=$$PWD; checkout=$$(mktemp -d); trap 'rm -rf "$$checkout"' EXIT; \
	git -C "$$checkout" init -q; \
	git -C "$$checkout" fetch -q --depth 1 "$(SQLMESH_REPO)" "$(SQLMESH_SHA)"; \
	git -C "$$checkout" checkout -q --detach FETCH_HEAD; \
	cd "$$checkout" && uv run --frozen python "$$estate/scripts/observe_sqlmesh.py" --estate "$$estate" --check .
```

To move the pin, raise `SQLMESH_SHA` in an estate pull request, run the script
against the new commit with `--domain commerce` in place of `--check`, and
commit `observed/sqlmesh.json` and any created contracts. `--domain` is the
`contracts/` folder new contracts go in; without it the script creates none and
fails for each model that needs one. The diff shows what changed in SQLMesh;
label new columns before merging.

## This example

`sqlmesh/` is a synthetic project: an external `raw.checkout_orders` table,
an inferred `commerce.orders` model, and two served models in
`agent_serving`. `estate/` holds their contracts, an Ossie model that places
`daily_revenue`, and the snapshot. `customer_orders.customer_key` hashes a
`direct` email and passes only with its waiver.

`make observe-sqlmesh` in the Stringline repository runs
`test_observe_sqlmesh.py`, six tests at a time, with SQLMesh at the version
`requirements.txt` pins (compiled from `requirements.in`); nothing else in
Stringline installs SQLMesh. To regenerate the snapshot after changing the
project, run from `estate/`:

```sh
uv run --isolated --no-project --python 3.12 --with-requirements ../requirements.txt \
  python ../observe_sqlmesh.py ../sqlmesh
```

## Limits

- BigQuery only: views are `project.dataset.table` and types are BigQuery
  types.
- Views are the production names: each model's name with the gateway's
  default project. `environment_catalog_mapping` is not applied.
- Column lineage follows what a column is computed from. A column used only
  in a filter or join condition does not count.
- The runtime check sees a macro only where its renders for 1970, 2000
  and 2100, for a run of one day or 31, for a table that exists or not, or
  for its runtime stage, differ. One that switches only inside a window those
  runs miss, such as during 2026 alone, passes, and so does one that asks
  SQLMesh whether it runs in production (`deployability_index`).
- The script reads the models, not what else writes their tables: a
  project's `before_all` and `after_all` statements, a scheduled query or a
  job outside SQLMesh.
- Lineage describes the current query, not the rows earlier versions of a
  model wrote. A forward-only model (`INCREMENTAL_UNMANAGED` by default, or any
  model with `forward_only true`) keeps those rows when its query changes, and
  an SCD type 2 model keeps every earlier version of a row. Before serving
  such a model, check what its earlier versions wrote, or rebuild it.
- Out of reach, beyond the waived findings above: what a statement the script
  lets through does (a `SET` of a session variable the query reads, a
  temporary function that shadows a built-in), a dataset named like a BigQuery
  function namespace (`SAFE`, `NET`), and anything else built to hide a read
  on purpose.
