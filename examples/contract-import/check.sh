#!/usr/bin/env bash
set -e

repo=$(cd "$(dirname "$0")/../.." && pwd)
export repo
cd "${1:?pass the path to a temporary copy of the commerce estate}"
cp "$repo/examples/contract-import/order_items.sql" .
cp "$repo/examples/contract-import/manifest.json" .
mkdir scripts scratch
export TMPDIR="$PWD/scratch"

stringline() {
    uv run --python 3.12 --project "$repo" --locked stringline "$@"
}
export -f stringline

extract_recipe() {
    awk -v section="$1" '
        $0 == "<!-- " section ":start -->" { recipe = 1; next }
        $0 == "<!-- " section ":end -->" { exit }
        recipe && /^```bash$/ { code = 1; next }
        recipe && /^```$/ { code = 0; next }
        recipe && code { print }
    ' "$repo/docs/recipes.md"
}

extract_recipe contract-tools > scripts/contract-tools.sh
extract_recipe contract-tool-version > scripts/contract-tool-version.sh
extract_recipe import-contract > scripts/import-contract.sh
bash scripts/contract-tool-version.sh
export UV_OFFLINE=1

# Each invocation starts a fresh Bash and uses the published script's error handling.
bash scripts/import-contract.sh order_items sql order_items.sql
sql_contract=contracts/commerce/order_items.odcs.yaml
test -s "$sql_contract"
cp "$sql_contract" first-import.yaml

expect_failure() {
    message=$1
    shift
    if bash scripts/import-contract.sh "$@" > failed-import.log 2>&1; then
        echo "Import unexpectedly succeeded: $*" >&2
        exit 1
    fi
    if ! grep -F "$message" failed-import.log; then
        cat failed-import.log >&2
        exit 1
    fi
}

expect_failure FileExistsError order_items sql order_items.sql
cmp "$sql_contract" first-import.yaml
expect_failure missing.sql missing sql missing.sql
test ! -e contracts/commerce/missing.odcs.yaml

bash scripts/import-contract.sh dbt_items dbt manifest.json
grep -Fx '  physicalName: warehouse_items' contracts/commerce/dbt_items.odcs.yaml
grep -Fx '  - name: quantity' contracts/commerce/dbt_items.odcs.yaml
expect_failure 'dbt model empty_items has no column metadata' empty_items dbt manifest.json
test ! -e contracts/commerce/empty_items.odcs.yaml
test -z "$(find scratch -name 'stringline-contract.*' -print)"

# The pinned tool's verdict on primary keys: a first key only adds a guarantee, a changed one is a break.
source scripts/contract-tools.sh
with_key() {
    uv run --python 3.12 --project "$repo" --locked python -c '
import sys, yaml
contract = yaml.safe_load(open("first-import.yaml"))
for column in contract["schema"][0]["properties"]:
    column.pop("primaryKey", None)
    column.pop("primaryKeyPosition", None)
for position, column in enumerate(contract["schema"][0]["properties"][:int(sys.argv[1])], 1):
    column.update(primaryKey=True, primaryKeyPosition=position)
print(yaml.safe_dump(contract, sort_keys=False))' "$1" > "scratch/key-$1.yaml"
}
with_key 0
with_key 1
with_key 2
key_changes() {
    datacontract breaking --no-inline-references "scratch/key-$1.yaml" "scratch/key-$2.yaml" --output-format json > scratch/key.log 2>&1
}
key_changes 0 2 || { cat scratch/key.log >&2; exit 1; }
for change in "1 2" "2 0"; do
    read -r before after <<< "$change"
    if key_changes "$before" "$after"; then
        echo "A changed primary key passed as no break: $change columns" >&2
        exit 1
    fi
    grep -F key-constraint-changed scratch/key.log > /dev/null || { cat scratch/key.log >&2; exit 1; }
done
