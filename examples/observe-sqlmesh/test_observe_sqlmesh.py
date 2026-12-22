"""Run observe_sqlmesh.py against the synthetic SQLMesh project and estate.

Run it in the pinned SQLMesh environment with STRINGLINE set to the command that runs this checkout's CLI, as
`make observe-sqlmesh` does.
"""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "observe_sqlmesh.py"
STRINGLINE = shlex.split(os.environ["STRINGLINE"])
DAILY = "contracts/commerce/daily_revenue.odcs.yaml"
CUSTOMERS = "contracts/commerce/customer_orders.odcs.yaml"
WAIVER = ('          - {property: lineageWaiver, value: "A SHA-256 hash of the email, served as a pseudonymous key. '
          'Reviewed by commerce, 2026-12-22."}\n')
CREATED = """\
# Created by observe_sqlmesh.py from acme-prod.agent_serving.daily_revenue. Review it, then label each column's personalData.
apiVersion: v3.2.0
kind: DataContract
id: "dataset:commerce/daily_revenue"
domain: commerce
name: daily_revenue
version: 0.1.0
status: draft
description:
  purpose: "Net revenue per order day."
customProperties:
  - {property: owner, value: "group:default/commerce"}
  - {property: bigqueryProject, value: acme-prod}
  - {property: bigqueryDataset, value: agent_serving}
  - {property: partitionField, value: order_date}
  - {property: requirePartitionFilter, value: true}
schema:
  - name: daily_revenue
    physicalName: daily_revenue
    physicalType: view
    properties:
      - {name: order_date, physicalType: DATE, description: "Day the orders were placed."}
      - {name: orders, physicalType: INT64, description: "Orders placed that day."}
      - {name: net_revenue, physicalType: NUMERIC, description: "Net revenue in EUR, excluding cancelled orders."}
"""


class ObserveSQLMesh(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        shutil.copytree(HERE / "sqlmesh", tmp / "sqlmesh")
        shutil.copytree(HERE / "estate", tmp / "estate")
        self.tmp, self.estate = tmp, tmp / "estate"
        # Any attempt to reach BigQuery fails: the script must load the project offline.
        self.env = {**os.environ, "GOOGLE_APPLICATION_CREDENTIALS": str(tmp / "no-credentials.json"),
                    "CLOUDSDK_CONFIG": str(tmp / "no-gcloud")}

    def edit(self, relative, old, new):
        path = self.tmp / relative
        text = path.read_text(encoding="utf-8")
        self.assertEqual(text.count(old), 1, f"{old!r} in {relative}")
        path.write_text(text.replace(old, new), encoding="utf-8")

    def observe(self, *args):
        return subprocess.run([sys.executable, str(SCRIPT), *args, "../sqlmesh"], cwd=self.estate, env=self.env,
                              capture_output=True, text=True, timeout=600)

    def assertPasses(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")

    def assertFails(self, result, *messages):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        for message in messages:
            self.assertIn(message, result.stderr)

    def stringline_errors(self):
        result = subprocess.run([*STRINGLINE, "check", "--json", str(self.estate)], capture_output=True, text=True,
                                timeout=600, env={k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"})
        findings = json.loads(result.stdout)
        return result.returncode, [f for f in findings if f["severity"] == "error"]

    def test_clean_pass(self):
        result = self.observe("--check")
        self.assertPasses(result)
        self.assertIn("column customer_key traces to acme-prod.raw.checkout_orders.customer_email, labelled direct in "
                      "contracts/commerce/checkout_orders.odcs.yaml; waived: A SHA-256 hash", result.stdout)
        self.assertEqual(self.stringline_errors(), (0, []))

    def test_write_mode_reproduces_the_estate(self):
        before = {path: path.read_bytes() for path in self.estate.rglob("*") if path.is_file()}
        self.assertPasses(self.observe("--domain", "commerce"))
        self.assertEqual({path: path.read_bytes() for path in self.estate.rglob("*") if path.is_file()}, before)
        self.assertFalse((self.tmp / "sqlmesh/.cache").exists())

    def test_column_missing_from_contract(self):
        self.edit(f"estate/{DAILY}", "      - {name: orders, physicalType: INT64, customProperties: "
                  "[{property: personalData, value: none}]}\n", "")
        self.assertFails(self.observe("--check"), f"{DAILY}: lacks columns of acme-prod.agent_serving.daily_revenue; "
                         "add them under schema[0].properties and label their personalData:\n"
                         '      - {name: orders, physicalType: INT64, description: "Orders placed that day."}')

    def test_column_extra_in_contract(self):
        self.edit(f"estate/{DAILY}", "    properties:\n", "    properties:\n      - {name: refunds, physicalType: INT64}\n")
        self.assertFails(self.observe("--check"),
                         f"{DAILY}: declares column refunds, which acme-prod.agent_serving.daily_revenue does not have")

    def test_type_mismatch(self):
        self.edit(f"estate/{DAILY}", "net_revenue, physicalType: NUMERIC", "net_revenue, physicalType: FLOAT64")
        self.assertFails(self.observe("--check"),
                         f"{DAILY}: column net_revenue is NUMERIC in acme-prod.agent_serving.daily_revenue but FLOAT64 here")

    def test_type_aliases_match(self):
        self.edit(f"estate/{DAILY}", "orders, physicalType: INT64", "orders, physicalType: integer")
        self.assertPasses(self.observe("--check"))

    def test_stale_snapshot(self):
        self.edit("sqlmesh/models/daily_revenue.sql", "'Orders placed that day.'", "'Orders placed on the day.'")
        self.assertFails(self.observe("--check"), "observed/sqlmesh.json: differs from the SQLMesh project")
        self.assertPasses(self.observe())
        self.assertIn('"description": "Orders placed on the day."',
                      (self.estate / "observed/sqlmesh.json").read_text(encoding="utf-8"))
        self.assertPasses(self.observe("--check"))

    def test_missing_contract_is_created(self):
        (self.estate / DAILY).unlink()
        self.assertFails(self.observe("--check"),
                         "acme-prod.agent_serving.daily_revenue: no contract names this view; run without --check")
        self.assertFails(self.observe(), "acme-prod.agent_serving.daily_revenue: no contract names this view; pass --domain")
        self.assertFalse((self.estate / DAILY).exists())
        result = self.observe("--domain", "commerce")
        self.assertPasses(result)
        self.assertIn(f"note: {DAILY}: created from acme-prod.agent_serving.daily_revenue", result.stdout)
        self.assertEqual((self.estate / DAILY).read_text(encoding="utf-8"), CREATED)
        self.assertPasses(self.observe("--check"))
        # Stringline accepts the new contract except for its columns, which await a personalData label.
        code, errors = self.stringline_errors()
        self.assertEqual(code, 1)
        self.assertEqual([(e["code"], e["file"], e["path"]) for e in errors],
                         [("SL-SRV-002", DAILY, f"schema[0].properties[{i}]") for i in range(3)])

    def test_existing_contract_is_never_rewritten(self):
        self.edit(f"estate/{CUSTOMERS}", "physicalName: customer_orders", "physicalName: customer_orders_v1")
        result = self.observe("--domain", "commerce")
        self.assertFails(result, f"{CUSTOMERS}: exists or is a link, so acme-prod.agent_serving.customer_orders "
                         "has no contract")
        self.assertIn("physicalName: customer_orders_v1", (self.estate / CUSTOMERS).read_text(encoding="utf-8"))

    def test_contract_is_never_written_through_a_link(self):
        (self.estate / DAILY).unlink()
        outside = self.tmp / "outside"
        outside.mkdir()
        (self.estate / "contracts/sales").symlink_to(outside, target_is_directory=True)
        self.assertFails(self.observe("--domain", "sales"), "contracts/sales/daily_revenue.odcs.yaml: exists or is a link")
        self.assertEqual(list(outside.iterdir()), [])

    def test_partition_properties_missing(self):
        self.edit(f"estate/{DAILY}", "  - {property: partitionField, value: order_date}\n"
                  "  - {property: requirePartitionFilter, value: true}\n", "")
        self.assertFails(self.observe("--check"),
                         f"{DAILY}: acme-prod.agent_serving.daily_revenue is partitioned by order_date, which its view "
                         "does not show; declare under customProperties:\n"
                         "  - {property: partitionField, value: order_date}\n"
                         "  - {property: requirePartitionFilter, value: true}")

    def test_partition_filter_not_required(self):
        self.edit(f"estate/{DAILY}", "requirePartitionFilter, value: true", "requirePartitionFilter, value: false")
        self.assertFails(self.observe("--check"), "is partitioned by order_date")

    def test_partition_field_wrong(self):
        self.edit(f"estate/{DAILY}", "partitionField, value: order_date", "partitionField, value: orders")
        self.assertFails(self.observe("--check"), "is partitioned by order_date")

    def test_lineage_to_direct_column_fails(self):
        self.edit(f"estate/{CUSTOMERS}", WAIVER, "")
        result = self.observe("--check")
        self.assertFails(result, f"{CUSTOMERS}: served column customer_key traces to "
                         "acme-prod.raw.checkout_orders.customer_email, labelled direct in "
                         "contracts/commerce/checkout_orders.odcs.yaml; add a reviewed lineageWaiver or stop serving it")
        self.assertNotIn("waived", result.stdout)

    def test_lineage_to_direct_column_passes_with_waiver(self):
        result = self.observe("--check")
        self.assertPasses(result)
        self.assertIn("customer_key traces to acme-prod.raw.checkout_orders.customer_email, labelled direct", result.stdout)

    def test_waiver_needs_a_reason(self):
        self.edit(f"estate/{CUSTOMERS}", WAIVER, '          - {property: lineageWaiver, value: " "}\n')
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: column customer_key: lineageWaiver needs a reason")

    def test_waiver_that_waives_nothing_fails(self):
        self.edit(f"estate/{CUSTOMERS}", "{name: orders, physicalType: INT64, customProperties: [",
                  "{name: orders, physicalType: INT64, customProperties: [{property: lineageWaiver, value: Reviewed}, ")
        self.assertFails(self.observe("--check"),
                         f"{CUSTOMERS}: column orders has a lineageWaiver but reads no direct or unassessed column")

    def test_lineage_to_unassessed_column_fails(self):
        # net_revenue reads status through commerce.orders, two models from the source.
        self.edit("estate/contracts/commerce/checkout_orders.odcs.yaml",
                  "{name: status, physicalType: STRING, customProperties: [{property: personalData, value: none}]}",
                  "{name: status, physicalType: STRING}")
        self.assertFails(self.observe("--check"), f"{DAILY}: served column net_revenue traces to "
                         "acme-prod.raw.checkout_orders.status, labelled unassessed")

    def test_lineage_to_source_without_contract_fails(self):
        (self.estate / "contracts/commerce/checkout_orders.odcs.yaml").unlink()
        self.assertFails(self.observe("--check"), f"{DAILY}: served column order_date traces to "
                         "acme-prod.raw.checkout_orders.placed_at, which no contract declares")

    def test_unresolved_lineage_fails(self):
        # Two tables SQLMesh knows nothing about: refund_id could come from either.
        self.edit("sqlmesh/models/customer_orders.sql", "  COUNT(order_id) AS orders\nFROM commerce.orders\n",
                  "  COUNT(refund_id) AS orders\nFROM commerce.orders\nJOIN `acme-prod`.raw.refunds USING (order_id)\n"
                  "JOIN `acme-prod`.raw.returns USING (order_id)\n")
        self.assertFails(self.observe("--check"), f'{CUSTOMERS}: served column orders reads "refund_id", which SQLMesh '
                         "lineage cannot resolve to a table")

    def test_served_model_must_declare_columns(self):
        self.edit("sqlmesh/models/customer_orders.sql", "  columns (\n    customer_key STRING,\n    orders INT64\n  ),\n", "")
        self.assertFails(self.observe("--check"), "acme-prod.agent_serving.customer_orders: a served model must "
                         "declare columns (...) in its MODEL block")

    def test_unreadable_contract_stops_everything(self):
        self.edit(f"estate/{CUSTOMERS}", "kind: DataContract\n", "kind: DataContract\nkind: again\n")
        (self.estate / DAILY).unlink()
        result = self.observe("--domain", "commerce")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("cannot read the estate's", result.stderr)
        self.assertFalse((self.estate / DAILY).exists())


if __name__ == "__main__":
    unittest.main()
