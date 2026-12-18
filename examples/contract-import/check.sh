#!/usr/bin/env bash
set -euo pipefail

repo=$(cd "$(dirname "$0")/../.." && pwd)
cd "${1:?pass the path to a temporary copy of the commerce estate}"
cp "$repo/examples/contract-import/order_items.sql" .

stringline() {
    uv run --python 3.12 --project "$repo" --locked stringline "$@"
}

# Run the published commands. The first block warms the uv cache.
awk '
    /^<!-- sql-import-example:start -->$/ { recipe = 1; next }
    /^<!-- sql-import-example:end -->$/ { exit }
    recipe && /^<!-- sql-import-example:offline -->$/ { print "export UV_OFFLINE=1"; next }
    recipe && /^```sh$/ { code = 1; next }
    recipe && /^```$/ { code = 0; next }
    recipe && code { print }
' "$repo/docs/recipes.md" > recipe.sh
source ./recipe.sh
test -s contracts/commerce/order_items.odcs.yaml
