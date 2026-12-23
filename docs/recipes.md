# Recipes

## Use the pinned contract tools

Use the `stringline` version pinned by your repository and run these commands
from its root. Save this Bash helper as `scripts/contract-tools.sh`. It uses
the datacontract-cli 1.2.12 pin and dependency constraints from
`stringline check --full`.

<!-- contract-tools:start -->

```bash
data_dir=${data_dir:-$(stringline data-dir)} || return
contract_tool() {
  uvx --isolated --python 3.12 -c "$data_dir/datacontract-requirements.txt" \
    --from "$(cat "$data_dir/datacontract-requirements.in")" "$@"
}
datacontract() {
  contract_tool datacontract "$@"
}
datacontract_bigquery() {
  uvx --isolated --python 3.12 -c "$data_dir/datacontract-requirements.txt" \
    --from 'datacontract-cli[bigquery]==1.2.12' datacontract "$@"
}
```

<!-- contract-tools:end -->

The BigQuery extra adds dependencies beyond the base lock. To pin those
versions, add another `-c` for your estate's constraints file.

<!-- contract-tool-version:start -->

```bash
source scripts/contract-tools.sh && datacontract --version
```

<!-- contract-tool-version:end -->

## Import one table

Each Stringline contract describes one schema object (`SL-CON-002`). Save
this as `scripts/import-contract.sh`. Set `org` to the organization from the
estate's `stringline.yaml`, and set the domain and an existing
[owner group](reference.md#ontology).

The importer emits ODCS 3.2.0. In 1.2.12, `--id` sets the ODCS ID and
`--owner` sets the ODCS team's name. The fix-up below supplies the
path-matching domain and name (`SL-CON-001`) and records the team's
Stringline group reference in the `owner` custom property. The script stops
on failure, cleans up the temporary import and creates the contract file
exclusively so a rerun can't overwrite an existing declaration.

<!-- import-contract:start -->

```bash
#!/usr/bin/env bash
set -euo pipefail
source scripts/contract-tools.sh

org=acme
domain=commerce
owner=commerce
table=${1:?pass the table or dbt model name}
format=${2:?pass sql, dbt, bigquery or bigquery-json}
shift 2
draft=$(mktemp "${TMPDIR:-/tmp}/stringline-contract.XXXXXXXX")
trap 'rm -f -- "$draft"' EXIT
options=(--id "dataset:$domain/$table" --owner "$owner"
  --json-schema "$data_dir/vendor/odcs-v3.2.0.json" --output "$draft")
manifest=

case "$format" in
  sql)
    datacontract import sql --source "$1" --dialect postgres "${options[@]}"
    ;;
  dbt)
    manifest=$1
    datacontract import dbt --source "$manifest" --model "$table" "${options[@]}"
    ;;
  bigquery)
    datacontract_bigquery import bigquery --project "$1" --dataset "$2" \
      --table "$3" "${options[@]}"
    ;;
  bigquery-json)
    datacontract import bigquery --source "$1" "${options[@]}"
    ;;
  *) echo "Unknown import format: $format" >&2; exit 2 ;;
esac

contract_tool python - "$draft" "$org" "$domain" "$table" "$manifest" <<'PY'
import json
import sys
from pathlib import Path

import yaml

source, org, domain, table, manifest = sys.argv[1:]
doc = yaml.safe_load(Path(source).read_text(encoding="utf-8"))
schemas = doc.get("schema", [])
if len(schemas) != 1:
    raise SystemExit("Expected exactly one imported schema object")
if manifest:
    nodes = json.loads(Path(manifest).read_text(encoding="utf-8"))["nodes"]
    models = [node for node in nodes.values()
              if node.get("resource_type") == "model" and node.get("name") == table]
    if len(models) != 1:
        raise SystemExit(f"Expected exactly one dbt model named {table}")
    model = models[0]
    if not model.get("columns"):
        raise SystemExit(f"dbt model {table} has no column metadata; import the warehouse relation instead")
    if not model.get("alias"):
        raise SystemExit(f"dbt model {table} has no physical alias in the manifest")
    schemas[0]["physicalName"] = model["alias"]
if not schemas[0].get("properties"):
    raise SystemExit("The imported schema has no columns")
doc.update(domain=domain, name=table)
doc.setdefault("customProperties", []).append({
    "property": "owner",
    "value": "group:default/" + doc["team"]["name"],
    "vendor": org,
})
dest = Path("contracts") / domain / f"{table}.odcs.yaml"
dest.parent.mkdir(parents=True, exist_ok=True)
with dest.open("x", encoding="utf-8") as output:
    yaml.safe_dump(doc, output, sort_keys=False)
PY
stringline check
```

<!-- import-contract:end -->

### From SQL

Put a single table's DDL in `order_items.sql`. Change `--dialect postgres`
in the script to match your DDL when needed.

```sh
bash scripts/import-contract.sh order_items sql order_items.sql
```

Review the imported column types, nullability and server settings before
committing. SQL imports can include placeholder connection settings.
Assess the columns as you review them. Columns without a `personalData`
label remain [unassessed](reference.md#datasets).

### From dbt

Use the name of a single model in the generated dbt manifest. The model's
alias becomes the contract schema's `physicalName`.

```sh
bash scripts/import-contract.sh order_items dbt target/manifest.json
```

When the manifest lacks columns, build the model and import its physical
relation from the warehouse. For BigQuery, use the manifest node's
`database` as the project, `schema` as the dataset and `alias` as the table.
For other warehouses, retrieve the relation's DDL and run the SQL import
with the matching dialect. Use the dbt model name as the first script
argument if you want to keep it as the Stringline dataset name.

### From BigQuery

For a live import, give the runner Google Application Default Credentials
with permission to read the table metadata. This example imports the
physical table `warehouse_items` as the Stringline dataset `order_items`.

```sh
bash scripts/import-contract.sh order_items bigquery example-project commerce warehouse_items
```

To import offline, supply a BigQuery table resource JSON file containing
`tableReference` and `schema.fields`.

```sh
bash scripts/import-contract.sh order_items bigquery-json table.json
```

## Test against a warehouse

Run this in a linked repository after [sync](linking.md), using a
read-only warehouse identity. The contract must have a BigQuery server
entry under `servers` with `server: warehouse`, `type: bigquery`, the
project and dataset, and a schema object that names the physical table.
The runner needs Application Default Credentials that can submit query
jobs and read the table. Save the [pinned helper](#use-the-pinned-contract-tools)
before running the following in Bash.

```sh
source scripts/contract-tools.sh && \
  datacontract_bigquery test --server warehouse --no-inline-references \
  --json-schema "$data_dir/vendor/odcs-v3.2.0.json" \
  stringline/contracts/commerce/orders.odcs.yaml
```

For an estate, pass the source contract under `contracts/` instead. Set
`--server` to match the server key if it differs (the live BigQuery importer
calls it `bigquery`). Run the check on a schedule where the credentials are
available. To include it in an estate check, add this to `estate.mk`.

```make
ESTATE_CHECKS += check-warehouse
check-warehouse:
	data_dir=$$($(STRINGLINE) data-dir) && . scripts/contract-tools.sh && \
	datacontract_bigquery test --server warehouse --no-inline-references \
	  --json-schema "$$data_dir/vendor/odcs-v3.2.0.json" \
	  contracts/commerce/orders.odcs.yaml
```

## Render contract documentation

Export one HTML page or publish a catalog from the estate root. Use the
local ODCS schema and turn off reference inlining for the individual export
so it doesn't try to fetch Stringline concept references. Source the
[pinned helper](#use-the-pinned-contract-tools) first.

```sh
datacontract export html contracts/commerce/order_items.odcs.yaml \
  --no-inline-references --json-schema "$data_dir/vendor/odcs-v3.2.0.json" \
  --output order_items.html
datacontract catalog --files 'contracts/**/*.odcs.yaml' --format html \
  --json-schema "$data_dir/vendor/odcs-v3.2.0.json" --output catalog/
```

Serve the generated catalog within the same access boundary as the contracts.

## Capture a sink adapter fixture

Use this for a mapping that transforms the payload. Add a synthetic
`input.json` and point the mapping's `fixtures` at its directory. In your
adapter test, feed that input through the real adapter and capture one
outbound JSON payload at the transport boundary. Use a local test transport
to capture the bytes the adapter would send.

For example, save this as `scripts/sink_fixture.py` in the estate. Replace
`run_adapter_and_capture_json` with your test harness's function, returning
the outbound request body as bytes.

```python
import argparse
import json
from pathlib import Path

from adapter_test_harness import run_adapter_and_capture_json

parser = argparse.ArgumentParser()
parser.add_argument("--check", action="store_true")
args = parser.parse_args()
fixture = Path("sinks/fixtures/bigquery/order.basic")
payload = json.loads((fixture / "input.json").read_bytes())
actual = json.loads(run_adapter_and_capture_json(payload))
rendered = json.dumps(actual, indent=2, sort_keys=True, allow_nan=False) + "\n"
expected = fixture / "expected.json"

if args.check:
    if not expected.is_file() or expected.read_text(encoding="utf-8") != rendered:
        raise SystemExit(f"{expected} differs from the adapter output")
else:
    expected.write_text(rendered, encoding="utf-8")
```

Run `python scripts/sink_fixture.py` to write the fixture and review the
JSON diff. Run the same script with `--check` in CI to compare the adapter's
current output with the committed file. If your estate runs the adapter's
test environment, wire it into `estate.mk`.

```make
ESTATE_CHECKS += check-sink-fixtures
check-sink-fixtures:
	python scripts/sink_fixture.py --check
```

`stringline check` validates the [fixture pair](reference.md#sinks) against
the declarations. The adapter test checks that the pair still describes
the actual transformation.

## Observe a SQLMesh project

[`examples/observe-sqlmesh`](../examples/observe-sqlmesh/) keeps a SQLMesh
project on BigQuery and an estate in step. Run its `observe_sqlmesh.py` in the
SQLMesh project's own environment, from a pinned Stringline release or a copy
saved as `scripts/observe_sqlmesh.py`. It loads the project without a warehouse
connection and writes `observed/sqlmesh.json`: each model's view as
`project.dataset.table`, with its columns, types, descriptions, grain,
partition column and `not_null` audits. For a model with no contract it creates a draft one, with
every column unassessed; for a contract that lacks a column it prints the
block to paste.

With `--check` it writes nothing and fails when the snapshot is stale, when
SQLMesh cannot tell a model's columns or types, when a model's declared
columns differ from what its query selects, when a model's columns or types
differ from its contract, and when a partitioned model's contract lacks
`partitionField` or `requirePartitionFilter: true`. It also fails when a
description in the contract is not the one the model has, when `required: true` and the
model's `not_null` audits disagree, and when the `primaryKey: true` columns are
not one of the model's grains, and when a served contract's table is no longer
built by any model. A served column passes only when SQLMesh lineage shows that every part of it comes from source
columns labelled `none` or `indirect`, or from nothing a table holds, such as
literals and date arithmetic. A `direct` or unassessed source fails, and so
does everything lineage may not see, broadly and on the safe side: whole-row
references, including in an `UNNEST`, functions sqlglot does not know (every
routine in a dataset among them), functions of no argument such as
`SESSION_USER()`, a `*` SQLMesh could not expand, named windows, `BY NAME` set
operations, Python models, managed SCD columns, custom merges,
self-references, any statement beside the query that could write a table,
and a query that renders differently for another run date, runtime stage or
table state. A `lineageWaiver` custom property on the served column, with the
reviewed reason as its value, accepts a failure. Lineage describes the
current query only: before serving a forward-only or SCD type 2 model, check
what its earlier versions wrote, or rebuild it.

To start small, add `--served-only`. It compares only the served models with
their contracts, asks for no contract of a source and
writes no snapshot. It does not trace lineage, so it cannot tell whether a
column labelled `none` is built from personal data. With the SQLMesh project in
the same repository as the estate, `estate.mk` needs only this:

```make
OBSERVE_SQLMESH := https://raw.githubusercontent.com/datatovalue/stringline/v0.4.0/examples/observe-sqlmesh/observe_sqlmesh.py
ESTATE_CHECKS += observe-sqlmesh
observe-sqlmesh:
	cd ../sqlmesh && uv run --frozen "$(OBSERVE_SQLMESH)" --estate "$(CURDIR)" --check --served-only .
```

With SQLMesh in another repository, pin its commit in `estate.mk` and check a
fresh checkout of it each run, so nothing an earlier pin or a local edit left behind is read.
The last line runs the script in the SQLMesh project's environment, here a uv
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

To move the pin, raise `SQLMESH_SHA`, run the script against the new commit
with `--domain <namespace>` in place of `--check`, and commit what it writes;
new contracts go in `contracts/<namespace>/`. The example's
[README](../examples/observe-sqlmesh/README.md) covers what is unresolved by
design, waivers and limits.
