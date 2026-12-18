# Recipes

## Use the pinned contract tools

Use the `stringline` version pinned by your repository and run these commands
from its root. The function below uses the same datacontract-cli 1.2.12 pin
and dependency constraints as `stringline check --full`.

<!-- sql-import-example:start -->

```sh
data_dir=$(stringline data-dir)
contract_tool() {
  uvx --isolated --python 3.12 -c "$data_dir/datacontract-requirements.txt" \
    --from "$(cat "$data_dir/datacontract-requirements.in")" "$@"
}
datacontract() {
  contract_tool datacontract "$@"
}
datacontract --version
```

<!-- sql-import-example:offline -->

## Import one table

Each Stringline contract describes one schema object (`SL-CON-002`). For
SQL, put a single table's DDL in `order_items.sql` and select its dialect.
These commands use `commerce` as the domain and owning group. Set
`org` to the organization from your estate's
`stringline.yaml` and use an existing [owner group](reference.md#ontology).

```sh
org=acme
domain=commerce
table=order_items
owner=commerce
draft=$(mktemp)
datacontract import sql --source "$table.sql" --dialect postgres \
  --id "dataset:$domain/$table" --owner "$owner" \
  --json-schema "$data_dir/vendor/odcs-v3.2.0.json" --output "$draft"
```

The importer emits ODCS 3.2.0. In 1.2.12, `--id` sets the ODCS ID and
`--owner` sets the ODCS team's name. The fix-up below supplies the
path-matching domain and name (`SL-CON-001`) and records the team's
Stringline group reference in the `owner` custom property. It creates a new
contract file so a rerun can't overwrite an existing declaration.

```sh
contract_tool python - "$draft" "$org" "$domain" "$table" <<'PY'
import sys
from pathlib import Path

import yaml

source, org, domain, table = sys.argv[1:]
doc = yaml.safe_load(Path(source).read_text(encoding="utf-8"))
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
rm "$draft"
stringline check
```

<!-- sql-import-example:end -->

Review the imported column types, nullability and server settings before
committing. SQL imports can include placeholder connection settings.
Assess the columns as you review them. Columns without a `personalData`
label remain [unassessed](reference.md#datasets).

### From dbt

Use the same variables and fix-up, replacing the SQL import with the
command below. Use a single `--model` from the generated dbt manifest.

```sh
datacontract import dbt --source target/manifest.json --model "$table" \
  --id "dataset:$domain/$table" --owner "$owner" \
  --json-schema "$data_dir/vendor/odcs-v3.2.0.json" --output "$draft"
```

### From BigQuery

For a live import, give the runner Google Application Default Credentials
with permission to read the table metadata. This wrapper retains the base
constraints and adds the BigQuery extra at the same CLI version. The extra's
additional dependencies resolve outside the base lock. To lock those too,
maintain a constraints file for the extra in your estate and pass it with
another `-c`.

```sh
datacontract_bigquery() {
  uvx --isolated --python 3.12 -c "$data_dir/datacontract-requirements.txt" \
    --from 'datacontract-cli[bigquery]==1.2.12' datacontract "$@"
}

datacontract_bigquery import bigquery --project example-project \
  --dataset "$domain" --table "$table" --id "dataset:$domain/$table" \
  --owner "$owner" --json-schema "$data_dir/vendor/odcs-v3.2.0.json" \
  --output "$draft"
```

Use the same fix-up after importing. To import offline, run
`datacontract import bigquery` with `--source table.json` in place of
`--project`, `--dataset` and `--table`. Supply a BigQuery table resource
JSON file containing `tableReference` and `schema.fields`.

## Test against a warehouse

Run this in a linked repository after [sync](linking.md), using a
read-only warehouse identity. The contract must have a BigQuery server
entry under `servers` with `server: warehouse`, `type: bigquery`, the
project and dataset, and a schema object that names the physical table.
The runner needs Application Default Credentials that can submit query
jobs and read the table.

```sh
datacontract_bigquery test --server warehouse --no-inline-references \
  --json-schema "$data_dir/vendor/odcs-v3.2.0.json" \
  stringline/contracts/commerce/orders.odcs.yaml
```

For an estate, pass the source contract under `contracts/` instead. Set
`--server` to match the server key if it differs (the live BigQuery importer
calls it `bigquery`). Run the check on a schedule where the credentials are
available. To include it in an estate check, put the command in an
`estate.mk` target and add that target to `ESTATE_CHECKS`.

## Render contract documentation

Export one HTML page or publish a catalog from the estate root. Use the
local ODCS schema and turn off reference inlining for the individual export
so it doesn't try to fetch Stringline concept references.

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
