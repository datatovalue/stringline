"""Run observe_sqlmesh.py against the synthetic SQLMesh project and estate.

Run it in the pinned SQLMesh environment with STRINGLINE set to the command that runs this checkout's CLI, as
`make observe-sqlmesh` does. It runs six tests at a time; name tests as arguments to run only those.
"""
from concurrent.futures import ThreadPoolExecutor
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
SOURCE = "estate/contracts/commerce/checkout_orders.odcs.yaml"
QUERY = "  TO_HEX(SHA256(customer_email)) AS customer_key,\n  COUNT(order_id) AS orders\nFROM commerce.orders\nGROUP BY customer_key\n"
INCREMENTAL = "  kind INCREMENTAL_BY_UNIQUE_KEY (unique_key customer_key),\n"
NEXT = "; add a reviewed lineageWaiver, or stop serving it"
REWRITE = "; rewrite the SQL so lineage can follow it, add a reviewed lineageWaiver, or stop serving it"
MODEL_FIX = "; change that model so lineage can follow it, add a reviewed lineageWaiver, or stop serving it"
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
      - {name: order_date, physicalType: DATE, primaryKey: true, required: true, description: "Day the orders were placed."}
      - {name: orders, physicalType: INT64, description: "Orders placed that day."}
      - {name: net_revenue, physicalType: NUMERIC, required: true, description: "Net revenue in EUR, excluding cancelled orders."}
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

    def serve(self, query, waiver=False):
        """Replace the query of the served customer_orders, which keeps its columns customer_key and orders."""
        self.edit("sqlmesh/models/customer_orders.sql", QUERY, query + "\n")
        if not waiver:
            self.edit(f"estate/{CUSTOMERS}", WAIVER, "")

    def write(self, relative, text):
        (self.tmp / relative).parent.mkdir(parents=True, exist_ok=True)
        (self.tmp / relative).write_text(text, encoding="utf-8")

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
        self.edit(f"estate/{DAILY}", "      - {name: orders, physicalType: INT64, description: Orders placed "
                  "that day., customProperties: [{property: personalData, value: none}]}\n", "")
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
        self.edit(f"estate/{DAILY}", "Orders placed that day.", "Orders placed on the day.")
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

    def test_descriptions_must_match(self):
        self.edit(f"estate/{DAILY}", "purpose: Net revenue per order day.", "purpose: Gross revenue per order day.")
        self.edit(f"estate/{DAILY}", "description: Orders placed that day., ", "")
        self.assertFails(self.observe("--check"),
                         f"{DAILY}: its description is not the one of acme-prod.agent_serving.daily_revenue; under "
                         'description, set\n  purpose: "Net revenue per order day."',
                         f"{DAILY}: column orders: its description is not the one in "
                         'acme-prod.agent_serving.daily_revenue; set\n  description: "Orders placed that day."')

    def test_description_spacing_and_a_model_without_one_pass(self):
        self.edit(f"estate/{DAILY}", "purpose: Net revenue per order day.", "purpose: >\n    Net revenue\n    per order day.")
        self.edit("sqlmesh/models/customer_orders.sql",
                  "    customer_key = 'SHA-256 of the customer email, hex encoded.',\n", "")
        self.assertPasses(self.observe("--check", "--served-only"))

    def test_required_must_match_the_not_null_audit(self):
        self.edit(f"estate/{DAILY}", "physicalType: NUMERIC, required: true", "physicalType: NUMERIC")
        self.edit(f"estate/{DAILY}", "orders, physicalType: INT64", "orders, physicalType: INT64, required: true")
        self.assertFails(self.observe("--check"),
                         f"{DAILY}: column net_revenue: acme-prod.agent_serving.daily_revenue audits it as not_null; "
                         "set required: true",
                         f"{DAILY}: column orders: it is required, but acme-prod.agent_serving.daily_revenue has no "
                         "not_null audit for it; add the audit, or remove required")

    def test_audit_that_lets_a_null_through_requires_nothing(self):
        audit = "not_null(columns := (order_date, net_revenue))"
        for weaker in ("not_null(columns := (order_date, net_revenue), condition := orders > 0)",
                       "not_null(columns := (order_date, net_revenue), blocking := false)",
                       "not_null_non_blocking(columns := (order_date, net_revenue))"):
            with self.subTest(weaker):
                self.edit("sqlmesh/models/daily_revenue.sql", audit, weaker)
                self.assertFails(self.observe("--check", "--served-only"), "column order_date: it is required, but",
                                 "column net_revenue: it is required, but")
                self.edit("sqlmesh/models/daily_revenue.sql", weaker, audit)

    def test_primary_key_must_be_a_grain(self):
        self.edit(f"estate/{DAILY}", "primaryKey: true, ", "")
        self.edit("sqlmesh/models/customer_orders.sql", "  grain customer_key,\n", "")
        self.assertFails(self.observe("--check"),
                         f"{DAILY}: its primary key is missing, but the grain of acme-prod.agent_serving.daily_revenue is "
                         "order_date; set primaryKey: true on exactly those columns",
                         f"{CUSTOMERS}: its primary key is customer_key, but acme-prod.agent_serving.customer_orders "
                         "declares no grain of columns; add the grain, or remove primaryKey")

    def test_primary_key_matches_any_grain(self):
        self.edit("sqlmesh/models/customer_orders.sql", "grain customer_key", "grains ((orders, customer_key), customer_key)")
        self.assertPasses(self.observe("--check", "--served-only"))

    def test_merge_key_is_the_grain_and_an_scd_key_is_not(self):
        path = "sqlmesh/models/customer_orders.sql"
        self.edit(path, "  kind FULL,\n  grain customer_key,\n", INCREMENTAL)
        self.assertPasses(self.observe("--check", "--served-only"))
        composite = "  kind INCREMENTAL_BY_UNIQUE_KEY (unique_key (customer_key, orders)),\n"
        self.edit(path, INCREMENTAL, composite)
        self.assertFails(self.observe("--check", "--served-only"), f"{CUSTOMERS}: its primary key is customer_key, but "
                         "the grain of acme-prod.agent_serving.customer_orders is customer_key, orders;")
        self.edit(path, composite, "  kind SCD_TYPE_2_BY_COLUMN (unique_key customer_key, columns [orders]),\n")
        self.assertFails(self.observe("--check", "--served-only"), "declares no grain of columns")

    def test_served_only_asks_nothing_about_sources(self):
        (self.estate / "contracts/commerce/checkout_orders.odcs.yaml").unlink()
        (self.estate / "contracts/commerce/orders.odcs.yaml").unlink()
        (self.estate / "observed/sqlmesh.json").unlink()
        self.assertFails(self.observe("--check"), "acme-prod.commerce.orders: no contract names this view")
        result = self.observe("--check", "--served-only")
        self.assertPasses(result)
        self.assertIn("note: served models compared: 2 of 2; --served-only does not trace their columns to the sources, so "
                      "nothing here checks a personalData label", result.stdout)
        self.assertPasses(self.observe("--served-only"))
        self.assertFalse((self.estate / "observed/sqlmesh.json").exists())

    def test_served_only_still_compares_and_needs_a_contract(self):
        self.edit(f"estate/{DAILY}", "net_revenue, physicalType: NUMERIC", "net_revenue, physicalType: FLOAT64")
        (self.estate / CUSTOMERS).unlink()
        result = self.observe("--check", "--served-only")
        self.assertFails(result, f"{DAILY}: column net_revenue is NUMERIC in",
                         "acme-prod.agent_serving.customer_orders: no contract names this view")
        self.assertIn("served models compared: 1 of 2", result.stdout)

    def test_served_only_counts_a_contract_with_a_served_server(self):
        self.edit("estate/contracts/commerce/orders.odcs.yaml", "customProperties:\n  - {property: owner",
                  "servers:\n  - {server: prod, type: bigquery, project: acme-prod, dataset: agent_serving}\n"
                  "customProperties:\n  - {property: owner")
        self.edit("estate/contracts/commerce/orders.odcs.yaml", "purpose: ", "purpose: Not ")
        self.assertFails(self.observe("--check", "--served-only"), "contracts/commerce/orders.odcs.yaml: its description")

    def test_model_without_a_dataset_is_in_the_default_one(self):
        self.write("sqlmesh/models/sales.sql", "MODEL (name sales, kind FULL);\n\nSELECT * FROM raw.undeclared\n")
        self.edit("estate/stringline.yaml", "[acme-prod.agent_serving]", "[acme-prod.agent_serving, acme-prod.default]")
        self.assertFails(self.observe("--check", "--served-only"), "acme-prod.default.sales: SQLMesh cannot tell")

    def test_created_contract_placed_elsewhere_fails(self):
        (self.estate / DAILY).unlink()
        self.edit("estate/semantic/commerce.ossie.yaml", "[acme-prod, agent_serving, daily_revenue]",
                  "[acme-prod, other, daily_revenue]")
        self.assertFails(self.observe("--served-only", "--domain", "commerce"), "acme-prod.agent_serving.daily_revenue: the "
                         "contract created for it is placed elsewhere by an Ossie identifier")

    def test_audits_and_grains_are_read_as_sqlmesh_runs_them(self):
        path, audit = "sqlmesh/models/daily_revenue.sql", "not_null(columns := (order_date, net_revenue))"
        for same in ("not_null(columns := (order_date, (net_revenue), COALESCE(orders, 0)))",
                     "not_null(columns := (order_date, net_revenue), condition := TRUE)",
                     "not_null_non_blocking(columns := (order_date, net_revenue), blocking := true)"):
            with self.subTest(same):
                self.edit(path, audit, same)
                self.assertPasses(self.observe("--check", "--served-only"))
                self.edit(path, same, audit)
        self.edit(path, "grain order_date", "grain ((order_date, orders))")
        self.edit(path, audit, "not_null(columns := (order_date, day.net_revenue))")
        self.assertFails(self.observe("--check", "--served-only"), "is order_date, orders; set primaryKey",
                         "column net_revenue: it is required, but")

    def test_skipped_audit_requires_nothing(self):
        path = self.tmp / "sqlmesh/models/daily_revenue.sql"
        path.write_text(path.read_text(encoding="utf-8").rstrip() + ";\n\nAUDIT (name not_null, skip true);\n"
                        "SELECT * FROM @this_model WHERE FALSE\n", encoding="utf-8")
        self.assertFails(self.observe("--check", "--served-only"), "column net_revenue: it is required, but")

    def test_served_contract_without_a_model_fails(self):
        contract = (self.estate / CUSTOMERS).read_text(encoding="utf-8").replace("customer_orders", "old_orders")
        self.write("estate/contracts/commerce/old_orders.odcs.yaml", contract)
        gone = ("contracts/commerce/old_orders.odcs.yaml: serves acme-prod.agent_serving.old_orders, but no model builds "
                "it; remove the contract")
        self.assertFails(self.observe("--check", "--served-only"), gone)
        self.assertFails(self.observe("--check"), gone)
        # Something else may build a table in the same dataset, if the project says so.
        with (self.tmp / "sqlmesh/external_models.yaml").open("a", encoding="utf-8") as output:
            output.write("- name: '`acme-prod`.agent_serving.old_orders'\n  columns:\n    customer_key: STRING\n")
        self.assertPasses(self.observe("--check", "--served-only"))

    def test_served_contract_of_another_dataset_is_left_alone(self):
        contract = (self.estate / CUSTOMERS).read_text(encoding="utf-8").replace("customer_orders", "old_orders")
        self.write("estate/contracts/commerce/old_orders.odcs.yaml", contract.replace("agent_serving", "elsewhere"))
        self.edit("estate/stringline.yaml", "[acme-prod.agent_serving]", "[acme-prod.agent_serving, acme-prod.elsewhere]")
        self.assertPasses(self.observe("--check", "--served-only"))

    def test_served_only_needs_a_served_model(self):
        self.edit("estate/stringline.yaml", "[acme-prod.agent_serving]", "[acme-prod.elsewhere]")
        self.assertFails(self.observe("--check", "--served-only"), "no model of this project is served from "
                         "serving.datasets (acme-prod.elsewhere)")
        self.edit("estate/stringline.yaml", "serving:\n  maxPersonalData: indirect\n  datasets: [acme-prod.elsewhere]\n", "")
        self.assertFails(self.observe("--check", "--served-only"), "--served-only needs serving.datasets")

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
                         "contracts/commerce/checkout_orders.odcs.yaml" + NEXT)
        self.assertNotIn("waived", result.stdout)

    def test_lineage_to_direct_column_passes_with_waiver(self):
        result = self.observe("--check")
        self.assertPasses(result)
        self.assertIn("customer_key traces to acme-prod.raw.checkout_orders.customer_email, labelled direct", result.stdout)

    def test_waiver_needs_a_reason(self):
        self.edit(f"estate/{CUSTOMERS}", WAIVER, '          - {property: lineageWaiver, value: " "}\n')
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: column customer_key: lineageWaiver needs a reason")

    def test_waiver_that_waives_nothing_fails(self):
        self.edit(f"estate/{CUSTOMERS}", "customer placed., customProperties: [",
                  "customer placed., customProperties: [{property: lineageWaiver, value: Reviewed}, ")
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: column orders has a lineageWaiver, but lineage shows "
                         "it reads only none or indirect columns; remove the waiver")

    def test_lineage_to_unassessed_column_fails(self):
        # net_revenue reads status through commerce.orders, two models from the source.
        self.edit(SOURCE, "{name: status, physicalType: STRING, customProperties: [{property: personalData, value: none}]}",
                  "{name: status, physicalType: STRING}")
        self.assertFails(self.observe("--check"), f"{DAILY}: served column net_revenue traces to "
                         "acme-prod.raw.checkout_orders.status, labelled unassessed")

    def test_lineage_to_source_without_contract_fails(self):
        (self.tmp / SOURCE).unlink()
        self.assertFails(self.observe("--check"), f"{DAILY}: served column order_date traces to "
                         "acme-prod.raw.checkout_orders.placed_at, which no contract places; write a contract for "
                         "acme-prod.raw.checkout_orders with personalData labels, add a reviewed lineageWaiver, or stop "
                         "serving it")

    def test_unresolved_lineage_fails(self):
        # Two tables SQLMesh knows nothing about: refund_id could come from either.
        self.edit("sqlmesh/models/customer_orders.sql", "  COUNT(order_id) AS orders\nFROM commerce.orders\n",
                  "  COUNT(refund_id) AS orders\nFROM commerce.orders\nJOIN `acme-prod`.raw.refunds USING (order_id)\n"
                  "JOIN `acme-prod`.raw.returns USING (order_id)\n")
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: served column orders reads refund_id in "
                         "acme-prod.agent_serving.customer_orders, which lineage cannot trace to a table column" + REWRITE)

    # Failing closed must not fail always: these read nothing or only columns labelled none.
    def test_literal_and_count_star_pass(self):
        self.serve("  'x' AS customer_key,\n  COUNT(*) AS orders\nFROM commerce.orders")
        self.assertPasses(self.observe("--check"))

    def test_current_date_passes(self):
        self.serve("  CAST(CURRENT_DATE() AS STRING) AS customer_key,\n  COUNT(*) AS orders\nFROM commerce.orders")
        self.assertPasses(self.observe("--check"))

    def test_plain_safe_column_passes(self):
        self.serve("  CAST(order_id AS STRING) AS customer_key,\n  COUNT(*) AS orders\nFROM commerce.orders\nGROUP BY 1")
        self.assertPasses(self.observe("--check"))

    def test_date_filtered_incremental_model_passes(self):
        # daily_revenue filters on @start_ds and @end_ds, which render differently for every run.
        self.assertIn("@start_ds AND @end_ds", (self.tmp / "sqlmesh/models/daily_revenue.sql").read_text())
        result = self.observe("--check")
        self.assertPasses(result)
        self.assertNotIn("daily_revenue", result.stdout)

    def test_column_that_reads_no_known_column_is_unresolved(self):
        # SESSION_USER() reads no column, and returns the email of whoever runs the query.
        self.serve("  SESSION_USER() AS customer_key,\n  COUNT(*) AS orders\nFROM commerce.orders")
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: served column customer_key reads SESSION_USER() in "
                         "acme-prod.agent_serving.customer_orders, which lineage cannot trace to a table column" + REWRITE)

    def test_column_free_function_beside_a_column_is_unresolved(self):
        # Lineage follows order_id here and would label the column by it alone.
        self.serve("  CONCAT(CAST(order_id AS STRING), SESSION_USER()) AS customer_key,\n  COUNT(*) AS orders\n"
                   "FROM commerce.orders\nGROUP BY order_id")
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: served column customer_key reads SESSION_USER() in "
                         "acme-prod.agent_serving.customer_orders, which lineage cannot trace to a table column" + REWRITE)

    def test_whole_row_is_unresolved(self):
        expected = (f"{CUSTOMERS}: served column customer_key reads the whole row `o` in "
                    "acme-prod.agent_serving.customer_orders; select its columns by name, add a reviewed lineageWaiver, "
                    "or stop serving it")
        self.serve("  TO_JSON_STRING(o) AS customer_key,\n  1 AS orders\nFROM commerce.orders AS o")
        self.assertFails(self.observe("--check"), expected)
        self.edit("sqlmesh/models/customer_orders.sql", "TO_JSON_STRING(o)", "ANY_VALUE(o).customer_email")
        self.assertFails(self.observe("--check"), expected)

    def test_whole_row_dedupe_is_unresolved(self):
        # Lineage sees only order_id here, though r is a whole row of orders.
        self.serve("  r.customer_email AS customer_key,\n  1 AS orders\nFROM (SELECT ARRAY_AGG(o ORDER BY order_id "
                   "LIMIT 1)[OFFSET(0)] AS r FROM commerce.orders AS o GROUP BY order_id)")
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: served column customer_key reads the whole row `o`")

    def test_unnest_is_read_for_what_it_hides(self):
        # Lineage stops at the UNNEST alias and follows only the columns inside it.
        whole_row = (f"{CUSTOMERS}: served column customer_key reads the whole row `o` in "
                     "acme-prod.agent_serving.customer_orders; select its columns by name" + NEXT.replace(";", ","))
        self.serve("  a.customer_email AS customer_key,\n  1 AS orders\nFROM commerce.orders AS o, UNNEST([o]) AS a")
        self.assertFails(self.observe("--check"), whole_row)
        self.edit("sqlmesh/models/customer_orders.sql", "a.customer_email AS customer_key", "a AS customer_key")
        self.edit("sqlmesh/models/customer_orders.sql", "UNNEST([o])", "UNNEST([o.order_id, TO_JSON_STRING(o)])")
        self.assertFails(self.observe("--check"), whole_row)
        self.edit("sqlmesh/models/customer_orders.sql", "[o.order_id, TO_JSON_STRING(o)]", "[SESSION_USER()]")
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: served column customer_key reads SESSION_USER() in "
                         "acme-prod.agent_serving.customer_orders, which lineage cannot trace to a table column" + REWRITE)

    def test_unnest_of_a_query_is_unresolved(self):
        # Lineage resolves the inner commerce.orders to the CTE named orders, so it sees order_date instead of the email.
        self.serve("  CONCAT(CAST(orders.order_date AS STRING), ':', email) AS customer_key,\n  1 AS orders\n"
                   "FROM (SELECT DISTINCT order_date FROM commerce.orders) AS orders\n"
                   "CROSS JOIN UNNEST(ARRAY(SELECT DISTINCT customer_email FROM commerce.orders)) AS email")
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: served column customer_key reads an UNNEST of a query in "
                         "acme-prod.agent_serving.customer_orders, which lineage cannot follow reliably; move that query "
                         "into a CTE and join it" + NEXT.replace(";", ","))

    def test_pivot_is_read_for_what_it_hides(self):
        # Lineage follows only the columns in the PIVOT, so from the whole row o it sees order_date alone.
        self.serve("  paid.customer_email AS customer_key,\n  1 AS orders\nFROM p")
        self.edit("sqlmesh/models/customer_orders.sql", "SELECT\n  paid", "WITH o AS (SELECT * FROM commerce.orders), p AS (\n"
                  "  SELECT * FROM o PIVOT(ANY_VALUE(o HAVING MAX order_date) FOR status IN ('paid'))\n)\nSELECT\n  paid")
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: served column customer_key reads the whole row `o` in "
                         "acme-prod.agent_serving.customer_orders; select its columns by name" + NEXT.replace(";", ","))

    def test_pivot_of_safe_columns_passes(self):
        self.serve("  CAST(paid AS STRING) AS customer_key,\n  1 AS orders\nFROM (SELECT status, order_date FROM "
                   "commerce.orders)\nPIVOT(MAX(order_date) FOR status IN ('paid'))")
        self.assertPasses(self.observe("--check"))

    def test_unexpanded_star_is_unresolved(self):
        # raw.pairs (id, customer_email) is unknown to SQLMesh, so lineage counts p.* as one column and pairs k with
        # 'old', where BigQuery puts customer_email.
        self.serve("  u.k AS customer_key,\n  1 AS orders\nFROM (\n  SELECT '' AS id, '' AS k, '' AS src\n  UNION ALL\n"
                   "  SELECT p.*, 'old' AS src FROM `acme-prod`.raw.pairs AS p\n) AS u")
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: served column customer_key comes from "
                         "acme-prod.agent_serving.customer_orders, which selects * from a source whose columns SQLMesh "
                         "does not know; declare the source's columns in external_models.yaml" + NEXT.replace(";", ","))

    def test_unknown_function_is_unresolved(self):
        # A routine may read any table; lineage sees only its arguments.
        self.edit(f"estate/{CUSTOMERS}", WAIVER, "")
        before = QUERY
        for name, call in (("commerce.lookup_email", "`commerce`.lookup_email"),
                           ("`acme-prod`.commerce.lookup_email", "`acme-prod`.`commerce`.lookup_email"),
                           ("`acme-prod.commerce.lookup_email`", "`acme-prod.commerce.lookup_email`"),
                           ("lookup_email", "lookup_email")):
            query = f"  {name}(order_id) AS customer_key,\n  1 AS orders\nFROM commerce.orders\n"
            self.edit("sqlmesh/models/customer_orders.sql", before, query)
            before = query
            self.assertFails(self.observe("--check"), f"{CUSTOMERS}: served column customer_key calls {call}"
                             "(`orders`.`order_id`) in acme-prod.agent_serving.customer_orders, a function lineage "
                             "cannot see into; inline it, add a reviewed lineageWaiver, or stop serving it")

    def test_ordinary_expressions_pass(self):
        # False alarms teach people to waive by habit. These read only columns labelled none.
        self.serve("  CONCAT(CAST(DATE_TRUNC(order_date, WEEK(MONDAY)) AS STRING),\n"
                   "    CAST(DATE_DIFF(CURRENT_DATE(), order_date, DAY) AS STRING),\n"
                   "    CAST(EXTRACT(DAYOFWEEK FROM order_date) AS STRING), CAST(SAFE_DIVIDE(net_minor, 100) AS STRING),\n"
                   "    COALESCE(status, ''), IF(status = 'cancelled', 'c', 'p'), CASE WHEN net_minor > 0 THEN 'p' END,\n"
                   "    CAST(IF(order_date >= DATE_SUB(CURRENT_DATE(), INTERVAL 7 DAY), 1, 0) AS STRING),\n"
                   "    CAST(ROW_NUMBER() OVER (PARTITION BY status ORDER BY order_date) AS STRING),\n"
                   "    CAST(report_day AS STRING), GENERATE_UUID(), CAST(RAND() AS STRING),\n"
                   "    CAST(ARRAY_LENGTH(IFNULL(SPLIT(status), [])) AS STRING)) AS customer_key,\n"
                   "  COUNT(*) OVER () AS orders\n"
                   "FROM commerce.orders, UNNEST(GENERATE_DATE_ARRAY('2026-01-01', CURRENT_DATE())) AS report_day")
        self.assertPasses(self.observe("--check"))

    def test_waiver_accepts_an_unresolved_column(self):
        self.serve("  TO_JSON_STRING(o) AS customer_key,\n  1 AS orders\nFROM commerce.orders AS o", waiver=True)
        result = self.observe("--check")
        self.assertPasses(result)
        self.assertIn(f"note: {CUSTOMERS}: column customer_key reads the whole row `o` in "
                      "acme-prod.agent_serving.customer_orders; waived: A SHA-256 hash", result.stdout)

    def test_union_by_name_is_unresolved(self):
        # Lineage pairs branches by position, so it sees order_id and status where b also holds the email.
        self.serve("  b AS customer_key,\n  1 AS orders\nFROM (\n  SELECT CAST(order_id AS STRING) AS b, status AS a "
                   "FROM commerce.orders\n  UNION ALL BY NAME\n  SELECT status AS a, customer_email AS b FROM "
                   "commerce.orders\n)")
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: served column customer_key comes from "
                         "acme-prod.agent_serving.customer_orders, which has a set operation BY NAME, which lineage matches by "
                         "position" + MODEL_FIX)

    def test_named_window_is_unresolved(self):
        self.serve("  CAST(COUNT(*) OVER w AS STRING) AS customer_key,\n  1 AS orders\nFROM commerce.orders\n"
                   "WINDOW w AS (PARTITION BY customer_email)")
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: served column customer_key uses the named window w in "
                         "acme-prod.agent_serving.customer_orders; write the window inline, add a reviewed "
                         "lineageWaiver, or stop serving it")

    def test_declared_columns_must_match_the_query(self):
        # SQLMesh creates this view as (safe_id, email) AS SELECT customer_email, ...: the email under a safe name.
        self.write("sqlmesh/models/customers.sql", "MODEL (name commerce.customers, kind VIEW, columns (safe_id STRING, "
                   "email STRING));\nSELECT customer_email AS email, CAST(order_id AS STRING) AS safe_id\n"
                   "FROM `acme-prod`.raw.checkout_orders\n")
        self.serve("  safe_id AS customer_key,\n  1 AS orders\nFROM commerce.customers")
        self.assertFails(self.observe("--check"), "acme-prod.commerce.customers: its MODEL block declares columns "
                         "(safe_id, email) but its query selects (email, safe_id); SQLMesh names the query's columns by "
                         "position, so declare the same names in the same order")

    def test_runtime_macro_is_unresolved(self):
        # Lineage renders for 1970 while loading; a run in 2026, or one evaluating, selects the email.
        self.edit("sqlmesh/models/customer_orders.sql", "  kind FULL,\n", INCREMENTAL)
        self.serve("  @IF(@start_ds >= '2026-01-01', customer_email, CAST(order_id AS STRING)) AS customer_key,\n"
                   "  COUNT(order_id) AS orders\nFROM commerce.orders\nGROUP BY customer_key")
        expected = (f"{CUSTOMERS}: served column customer_key comes from acme-prod.agent_serving.customer_orders, which "
                    "renders another query for another run date, stage or table state" + MODEL_FIX)
        self.assertFails(self.observe("--check"), expected)
        self.edit("sqlmesh/models/customer_orders.sql", "@start_ds >= '2026-01-01'", "@runtime_stage = 'evaluating'")
        self.assertFails(self.observe("--check"), expected)
        # A backfill of several days.
        self.edit("sqlmesh/models/customer_orders.sql", "@runtime_stage = 'evaluating'", "@start_ds < @end_ds")
        self.assertFails(self.observe("--check"), expected)
        # A run once the table exists.
        self.edit("sqlmesh/models/customer_orders.sql", "SELECT\n  @IF(@start_ds < @end_ds, customer_email, "
                  "CAST(order_id AS STRING)) AS customer_key,\n", "JINJA_QUERY_BEGIN;\nSELECT\n  {% if "
                  "snapshot_table_exists | default(false) %}customer_email{% else %}CAST(order_id AS STRING){% endif %} "
                  "AS customer_key,\n")
        self.edit("sqlmesh/models/customer_orders.sql", "GROUP BY customer_key\n", "GROUP BY customer_key;\nJINJA_END;\n")
        self.assertFails(self.observe("--check"), expected)

    def test_unsupported_kind_is_unresolved(self):
        self.edit("sqlmesh/models/customer_orders.sql", "  kind FULL,\n", "  kind MANAGED,\n")
        self.edit(f"estate/{CUSTOMERS}", WAIVER, "")
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: served column customer_key comes from "
                         "acme-prod.agent_serving.customer_orders, which is a MANAGED model" + MODEL_FIX)

    def test_custom_merge_is_unresolved(self):
        # The merge copies current_email into previous_email, which the query selects as NULL.
        self.write("sqlmesh/models/emails.sql", "MODEL (name commerce.emails, kind INCREMENTAL_BY_UNIQUE_KEY (unique_key "
                   "order_id, when_matched (WHEN MATCHED THEN UPDATE SET target.previous_email = source.current_email)), "
                   "columns (order_id STRING, current_email STRING, previous_email STRING));\nSELECT order_id, "
                   "customer_email AS current_email, CAST(NULL AS STRING) AS previous_email FROM commerce.orders\n")
        self.serve("  previous_email AS customer_key,\n  1 AS orders\nFROM commerce.emails")
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: served column customer_key comes from "
                         "acme-prod.commerce.emails, which merges rows with a custom when_matched" + MODEL_FIX)

    def test_statement_beside_the_query_is_unresolved(self):
        fix = "; drop that statement or move its work into the query" + NEXT.replace(";", ",")
        update = "UPDATE @this_model SET customer_key = (SELECT MAX(customer_email) FROM commerce.orders) WHERE TRUE"
        self.serve(f"  CAST(NULL AS STRING) AS customer_key,\n  1 AS orders\nFROM commerce.orders;\n\n{update}")
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: served column customer_key comes from "
                         "acme-prod.agent_serving.customer_orders, which has a post-statement that may change its table: "
                         "UPDATE @this_model SET customer_key = (SELECT MAX(customer_email) FROM commerce." + fix)
        # Before the query, an incremental model's update changes the rows earlier runs wrote.
        self.edit("sqlmesh/models/customer_orders.sql", "  kind FULL,\n", INCREMENTAL)
        self.edit("sqlmesh/models/customer_orders.sql", "\n\nSELECT\n", f"\n\n{update};\n\nSELECT\n")
        self.edit("sqlmesh/models/customer_orders.sql", f"commerce.orders;\n\n{update}\n", "commerce.orders\n")
        self.assertFails(self.observe("--check"), "which has a pre-statement that may change its table: UPDATE @this_model", fix)
        self.edit("sqlmesh/models/customer_orders.sql", f"{update};\n\n", "")
        self.edit("sqlmesh/models/customer_orders.sql", "FROM commerce.orders\n", "FROM commerce.orders;\n\n"
                  "ON_VIRTUAL_UPDATE_BEGIN;\nCREATE OR REPLACE VIEW @this_model AS SELECT customer_email AS customer_key, "
                  "1 AS orders FROM commerce.orders;\nON_VIRTUAL_UPDATE_END;\n")
        self.assertFails(self.observe("--check"), "which has an on_virtual_update statement that may change its table: "
                         "CREATE OR REPLACE VIEW @this_model", fix)
        # Only a temporary function passes; a lasting one changes what other models call.
        self.edit("sqlmesh/models/customer_orders.sql", "\n\nSELECT\n", "\n\nCREATE FUNCTION commerce.mask(x STRING) AS "
                  "(x);\n\nSELECT\n")
        self.assertFails(self.observe("--check"), "which has a pre-statement that may change its table: CREATE FUNCTION")

    def test_statements_that_change_no_table_pass(self):
        self.edit("sqlmesh/models/customer_orders.sql", "\n\nSELECT\n", "\n\n@DEF(cutoff, 7);\nDECLARE n INT64 DEFAULT 1;"
                  "\nSET n = 2;\nCREATE TEMP FUNCTION plus_one(x INT64) AS (x + 1);\n\nSELECT\n")
        self.edit("sqlmesh/models/customer_orders.sql", "GROUP BY customer_key\n", "GROUP BY customer_key;\n\n"
                  "ON_VIRTUAL_UPDATE_BEGIN;\nGRANT `roles/bigquery.dataViewer` ON VIEW @this_model TO "
                  "\"group:analysts@example.com\";\nON_VIRTUAL_UPDATE_END;\n")
        self.assertPasses(self.observe("--check"))

    def test_seed_statement_is_unresolved(self):
        self.edit("sqlmesh/models/customer_orders.sql", "  kind FULL,\n", "  kind SEED (path '../seeds/customer_orders.csv'),\n")
        self.edit("sqlmesh/models/customer_orders.sql", ");\n\nSELECT\n" + QUERY, ");\n\n@INSERT_SEED();\n\nUPDATE "
                  "@this_model SET customer_key = (SELECT MAX(customer_email) FROM commerce.orders) WHERE TRUE;\n")
        self.write("sqlmesh/seeds/customer_orders.csv", "customer_key,orders\nx,1\n")
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: served column orders comes from "
                         "acme-prod.agent_serving.customer_orders, which has a post-statement that may change its table: "
                         "UPDATE @this_model")

    def test_self_reference_is_unresolved(self):
        # Its own contract's labels say nothing about what earlier runs wrote.
        self.edit("sqlmesh/models/customer_orders.sql", "  kind FULL,\n", INCREMENTAL)
        self.serve("  customer_key,\n  orders\nFROM agent_serving.customer_orders")
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: served column customer_key reads earlier rows of "
                         "acme-prod.agent_serving.customer_orders itself" + NEXT)

    def test_ossie_identifier_wins_over_bigquery_properties(self):
        # A reader finds this contract's table in masked, so its labels say nothing of raw.checkout_orders.
        self.edit("estate/semantic/commerce.ossie.yaml", "metrics:\n",
                  "  - name: checkout_orders\n    source: {kind: table, identifier: [acme-prod, masked, checkout_orders]}"
                  "\n    primary_key: [order_id]\n    fields:\n      - {name: order_id, expression: {sql: order_id}, "
                  "datatype: String}\nmetrics:\n")
        self.assertFails(self.observe("--check"), f"{DAILY}: served column order_date traces to "
                         "acme-prod.raw.checkout_orders.placed_at, which no contract places")

    def test_contract_without_project_places_nothing(self):
        # A reader would look for it in its own default project, which may be any project.
        self.edit(SOURCE, "  - {property: bigqueryProject, value: acme-prod}\n", "")
        self.assertFails(self.observe("--check"), f"{DAILY}: served column order_date traces to "
                         "acme-prod.raw.checkout_orders.placed_at, which no contract places; "
                         "contracts/commerce/checkout_orders.odcs.yaml gives bigqueryDataset without bigqueryProject; "
                         "add bigqueryProject acme-prod")

    def test_dataset_case_is_kept(self):
        # BigQuery dataset names are case-sensitive: AgentServing is served, agentserving is another dataset.
        self.edit("sqlmesh/models/customer_orders.sql", "name agent_serving.customer_orders", "name AgentServing.customer_orders")
        self.edit("estate/stringline.yaml", "[acme-prod.agent_serving]", "[acme-prod.agent_serving, acme-prod.AgentServing]")
        self.edit(f"estate/{CUSTOMERS}", "bigqueryDataset, value: agent_serving", "bigqueryDataset, value: agentserving")
        self.assertFails(self.observe("--domain", "commerce"), "acme-prod.AgentServing.customer_orders: no contract names "
                         "this view; contracts/commerce/customer_orders.odcs.yaml places its table at "
                         "acme-prod.agentserving.customer_orders; spell its dataset and table as "
                         "acme-prod.AgentServing.customer_orders")

    def test_nested_direct_property_counts(self):
        self.edit("sqlmesh/external_models.yaml", "    placed_at: TIMESTAMP\n",
                  "    placed_at: TIMESTAMP\n    contact: STRUCT<email STRING>\n")
        placed = "physicalType: TIMESTAMP, customProperties: [{property: personalData, value: none}]}\n"
        self.edit(SOURCE, placed, placed + "      - name: contact\n        physicalType: STRUCT<email STRING>\n"
                  "        customProperties: [{property: personalData, value: none}]\n        properties:\n"
                  "          - {name: email, physicalType: STRING, customProperties: [{property: personalData, value: "
                  "direct}]}\n")
        self.serve("  r.contact.email AS customer_key,\n  1 AS orders\nFROM `acme-prod`.raw.checkout_orders AS r")
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: served column customer_key traces to "
                         "acme-prod.raw.checkout_orders.contact, labelled direct in "
                         "contracts/commerce/checkout_orders.odcs.yaml" + NEXT)

    def test_map_value_label_counts(self):
        self.edit("sqlmesh/external_models.yaml", "    placed_at: TIMESTAMP\n", "    placed_at: TIMESTAMP\n    contact: JSON\n")
        placed = "physicalType: TIMESTAMP, customProperties: [{property: personalData, value: none}]}\n"
        self.edit(SOURCE, placed, placed + "      - name: contact\n        physicalType: JSON\n        logicalType: map\n"
                  "        customProperties: [{property: personalData, value: none}]\n        map:\n"
                  "          key: {name: key, logicalType: string}\n          value: {name: value, logicalType: string, "
                  "customProperties: [{property: personalData, value: direct}]}\n")
        self.serve("  JSON_VALUE(r.contact, '$.email') AS customer_key,\n  1 AS orders\n"
                   "FROM `acme-prod`.raw.checkout_orders AS r")
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: served column customer_key traces to "
                         "acme-prod.raw.checkout_orders.contact, labelled direct in "
                         "contracts/commerce/checkout_orders.odcs.yaml" + NEXT)

    def test_served_seed_is_checked_against_its_own_labels(self):
        self.edit("sqlmesh/models/customer_orders.sql", "  kind FULL,\n", "  kind SEED (path '../seeds/customer_orders.csv'),\n")
        self.edit("sqlmesh/models/customer_orders.sql", ");\n\nSELECT\n" + QUERY, ");\n")
        self.write("sqlmesh/seeds/customer_orders.csv", "customer_key,orders\nada@example.com,1\n")
        self.edit(f"estate/{CUSTOMERS}", "          - {property: personalData, value: indirect}\n" + "          # "
                  "customer_key is built from checkout_orders.customer_email, which is direct.\n" + WAIVER,
                  "          - {property: personalData, value: direct}\n")
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: served column customer_key traces to "
                         "acme-prod.agent_serving.customer_orders.customer_key, labelled direct in " + CUSTOMERS + NEXT)

    def test_python_model_is_unresolved(self):
        (self.tmp / "sqlmesh/models/customer_orders.sql").unlink()
        self.write("sqlmesh/models/customer_orders.py", 'import pandas as pd\nfrom sqlmesh import model\n\n\n'
                   '@model("agent_serving.customer_orders", kind="FULL", columns={"customer_key": "STRING", "orders": '
                   '"INT64"})\ndef execute(context, **kwargs):\n    return pd.DataFrame([{"customer_key": "x", "orders": '
                   '1}])\n')
        self.edit(f"estate/{CUSTOMERS}", WAIVER, "")
        self.assertFails(self.observe(), f"{CUSTOMERS}: served column customer_key comes from "
                         "acme-prod.agent_serving.customer_orders, a Python model whose code lineage cannot read; rewrite "
                         "it in SQL, add a reviewed lineageWaiver, or stop serving it")

    def test_managed_scd_column_is_unresolved(self):
        # SQLMesh fills valid_from from placed_at, which lineage cannot see.
        self.write("sqlmesh/models/order_history.sql", "MODEL (name commerce.order_history, kind SCD_TYPE_2_BY_TIME "
                   "(unique_key order_id, updated_at_name placed_at, updated_at_as_valid_from true), columns (order_id "
                   "STRING, placed_at TIMESTAMP));\nSELECT order_id, placed_at FROM `acme-prod`.raw.checkout_orders\n")
        self.serve("  CAST(valid_from AS STRING) AS customer_key,\n  1 AS orders\nFROM commerce.order_history")
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: served column customer_key comes from "
                         "acme-prod.commerce.order_history.valid_from, which SQLMesh fills in itself" + NEXT)

    def test_unknown_columns_get_no_contract(self):
        self.write("sqlmesh/models/imported.sql", "MODEL (name commerce.imported, kind VIEW);\n"
                   "SELECT * FROM `acme-prod`.raw.undeclared\n")
        self.write("sqlmesh/models/typeless.sql", "MODEL (name commerce.typeless, kind VIEW);\n"
                   "SELECT x FROM `acme-prod`.raw.undeclared\n")
        fix = ("; declare them with columns (...) in its MODEL block, or its sources' columns in "
               "external_models.yaml")
        self.assertFails(self.observe("--domain", "commerce"),
                         "acme-prod.commerce.imported: SQLMesh cannot tell its columns" + fix,
                         "acme-prod.commerce.typeless: SQLMesh cannot tell the type of x" + fix)
        self.assertFalse((self.estate / "contracts/commerce/imported.odcs.yaml").exists())
        self.assertFalse((self.estate / "contracts/commerce/typeless.odcs.yaml").exists())

    def test_every_gateway_loads_offline(self):
        # SQLMesh builds every gateway's adapter while loading, so an unused one must not reach BigQuery either.
        self.edit("sqlmesh/config.yaml", "default_gateway: warehouse\n", "  dev:\n    connection:\n      type: bigquery\n"
                  "      method: oauth\n      project: acme-dev\ndefault_gateway: warehouse\n")
        self.assertPasses(self.observe("--check"))

    def test_column_named_twice_case_aside_fails(self):
        self.edit(f"estate/{CUSTOMERS}", WAIVER, "")
        self.edit(SOURCE, "      - {name: net_minor,", "      - {name: Customer_Email, physicalType: STRING, "
                  "customProperties: [{property: personalData, value: none}]}\n      - {name: net_minor,")
        self.assertFails(self.observe("--check"), f"{CUSTOMERS}: served column customer_key traces to "
                         "acme-prod.raw.checkout_orders.customer_email, which contracts/commerce/checkout_orders.odcs.yaml "
                         "names more than once, case aside; keep one, add a reviewed lineageWaiver, or stop serving it")
        self.edit(f"estate/{DAILY}", "    properties:\n", "    properties:\n      - {name: ORDERS, physicalType: INT64}\n")
        self.assertFails(self.observe("--check"), f"{DAILY}: names column orders more than once, case aside; keep one")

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


def main():
    tests = [test for test in unittest.defaultTestLoader.loadTestsFromTestCase(ObserveSQLMesh)
             if not sys.argv[1:] or test._testMethodName in sys.argv[1:]]

    def run(test):
        result = unittest.TestResult()
        test.run(result)
        return test, result

    failed = 0
    with ThreadPoolExecutor(6) as pool:
        for test, result in pool.map(run, tests):
            for _, trace in result.errors + result.failures:
                failed += 1
                print(f"FAIL: {test._testMethodName}\n{trace}", file=sys.stderr)
    print(f"{len(tests) - failed} of {len(tests)} tests passed")
    return 1 if failed or not tests else 0


if __name__ == "__main__":
    sys.exit(main())
