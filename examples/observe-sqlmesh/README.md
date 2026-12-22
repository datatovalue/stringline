# Observe a SQLMesh project

`observe_sqlmesh.py` keeps a SQLMesh project on BigQuery and a Stringline
estate in step. It is a recipe, not part of the CLI: save it in the estate as
`scripts/observe_sqlmesh.py` and run it from the estate root, in the SQLMesh
project's own environment.

```sh
python scripts/observe_sqlmesh.py --domain commerce path/to/sqlmesh   # write
python scripts/observe_sqlmesh.py --check path/to/sqlmesh             # CI
```

It loads the project with `sqlmesh.Context` and no warehouse connection: the
selected gateway's connection is swapped for an in-memory DuckDB whose catalog
is the gateway's default project, as SQLMesh's own unit tests do. The
gateway's connection must name its project (`project` for BigQuery). SQLMesh's
cache goes to a temporary folder, so the checkout stays untouched.

## What it does

A model is any SQLMesh model that SQLMesh builds: external and embedded models
have no view of their own. Its contract is the one whose Ossie
`source.identifier`, `bigqueryProject` and `bigqueryDataset` with its physical
name, or BigQuery server names the model's view, as an agent reader places it
(see [Serving](../../docs/reference.md#serving)).

- **Snapshot.** It writes `observed/sqlmesh.json`: each model's view as
  `project.dataset.table`, its column names, types and descriptions, its grain
  and its partition column. A model without `columns (...)` gets the types
  SQLMesh infers, marked `"columnsDeclared": false`. `--check` fails when the
  regenerated snapshot differs from the committed one.
- **Columns.** A contract must declare exactly the model's columns, with the
  same types. Types compare as BigQuery types, so `INTEGER` matches `INT64`.
  For a missing column it prints the block to paste. It never rewrites an
  existing contract.
- **Missing contracts.** Without `--check`, it creates
  `contracts/<domain>/<table>.odcs.yaml` for a model with no contract: its
  columns, types, descriptions and coordinates, and no `personalData` label.
  `stringline check` fails on a served contract until someone labels each
  column. `--owner` sets the owner group; it defaults to the domain.
- **Partitions.** Views carry no partitioning metadata, so a partitioned
  model's contract must declare `partitionField` as the model's partition
  column and `requirePartitionFilter: true`. SQLMesh partitions an
  `INCREMENTAL_BY_TIME_RANGE` model by its time column.
- **Served lineage.** A model is served when its contract or its view lands
  in `serving.datasets` from `stringline.yaml`. A served model must declare
  `columns (...)`. For each of its columns the script follows SQLMesh column
  lineage through every SQL model to the source columns: external models,
  seeds, Python models and tables SQLMesh does not define. A column fails when
  a source column is labelled `direct` or left unassessed, has no contract, or
  when lineage cannot resolve a column, unless the served column carries a
  waiver.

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

The estate pins the SQLMesh repository at a commit and checks that checkout.
Add this to `estate.mk`, with `.sqlmesh/` in `.gitignore`. The runner needs
read access to the SQLMesh repository, and the last line runs the script in
that project's environment; this one assumes a uv project.

```make
SQLMESH_REPO := https://github.com/acme/warehouse.git
SQLMESH_SHA := 0123456789abcdef0123456789abcdef01234567
ESTATE_CHECKS += observe-sqlmesh
observe-sqlmesh:
	git init -q .sqlmesh
	git -C .sqlmesh fetch -q --depth 1 "$(SQLMESH_REPO)" "$(SQLMESH_SHA)"
	git -C .sqlmesh checkout -q --force --detach FETCH_HEAD
	cd .sqlmesh && uv run --locked python ../scripts/observe_sqlmesh.py --estate .. --check .
```

To move the pin, raise `SQLMESH_SHA` in an estate pull request, run the script
without `--check` against the new commit, and commit `observed/sqlmesh.json`
and any created contracts. The diff shows what changed in SQLMesh; label new
columns before merging.

## This example

`sqlmesh/` is a synthetic project: an external `raw.checkout_orders` table,
an inferred `commerce.orders` model, and two served models in
`agent_serving`. `estate/` holds their contracts, an Ossie model that places
`daily_revenue`, and the snapshot. `customer_orders.customer_key` hashes a
`direct` email and passes only with its waiver.

`make observe-sqlmesh` in the Stringline repository runs
`test_observe_sqlmesh.py` with SQLMesh at the version `requirements.txt` pins
(compiled from `requirements.in`); nothing else in Stringline installs
SQLMesh. To regenerate the snapshot after changing the project, run from
`estate/`:

```sh
uv run --isolated --no-project --python 3.12 --with-requirements ../requirements.txt \
  python ../observe_sqlmesh.py ../sqlmesh
```

## Limits

- BigQuery only: views are `project.dataset.table` and types are BigQuery
  types.
- Views are the production names: each model's name with the gateway's
  default project. `environment_catalog_mapping` is not applied.
- Only the selected gateway goes offline. A model bound to another gateway
  needs that gateway's connection.
- Column lineage follows what a column is computed from. A column used only
  in a filter or join condition does not count.
