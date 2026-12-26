"""The serving ceiling and the metric keys an agent reader runs, checked on a copy of the example estate."""
import os
from pathlib import Path
import shutil
import tempfile
import unittest

import yaml

from test_stringline import EXAMPLE, cli, commit

CONTRACT = Path("contracts/commerce/orders.odcs.yaml")
MODEL = Path("semantic/commerce.ossie.yaml")


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.estate = self.tmp / "estate"
        shutil.copytree(EXAMPLE, self.estate)

    def check(self, reviewed=False, *args):
        env = os.environ | {"SCHEMA_CHANGE_REVIEWED": "1" if reviewed else "0"}
        return cli("check", "--root", str(self.estate), *args, cwd=self.tmp, env=env)

    def findings(self, result, codes):
        """The (code, severity, path and message) of each finding with one of codes."""
        found = []
        for line in result.stderr.splitlines():
            severity, _, rest = line.partition(": ") if line.startswith(("note: ", "warning: ")) else ("error", "", line)
            code, _, text = rest.partition(" ")
            if code in codes:
                found.append((code, severity, text))
        return found

    def edit(self, path, change):
        """Apply change to the parsed YAML at path and write it back."""
        doc = yaml.safe_load((self.estate / path).read_text())
        change(doc)
        (self.estate / path).write_text(yaml.safe_dump(doc, sort_keys=False))

    def serve(self, serving):
        self.edit(Path("stringline.yaml"), lambda doc: doc.update(serving=serving) if serving else doc.pop("serving", None))

    def properties(self, *pairs):
        def change(doc):
            doc["customProperties"] = [row for row in doc["customProperties"] if row["property"] in ("owner", "sourceEvent")]
            doc["customProperties"] += [{"property": key, "value": value} for key, value in pairs]
        self.edit(CONTRACT, change)

    def column(self, which, /, **fields):
        self.edit(CONTRACT, lambda doc: next(c for c in doc["schema"][0]["properties"] if c["name"] == which).update(fields))



class Serving(Fixture):
    def test_a_served_contract_needs_every_label_at_or_below_the_ceiling(self):
        self.serve({"maxPersonalData": "none", "datasets": ["acme-prod.commerce"]})
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.findings(result, {"SL-SRV-001", "SL-SRV-002"}), [
            ("SL-SRV-002", "error", f"{CONTRACT}:schema[0].properties[1]: served from acme-prod.commerce: personalData "
             "indirect is above the serving ceiling none"),
            ("SL-SRV-002", "error", f"{CONTRACT}:schema[0].properties[6]: served from acme-prod.commerce: needs a "
             "personalData label at or below none"),
        ])
        # A label is required whatever the ceiling.
        self.serve({"maxPersonalData": "direct", "datasets": ["acme-prod.commerce"]})
        self.assertEqual([code for code, *_ in self.findings(self.check(), {"SL-SRV-002"})], ["SL-SRV-002"])
        # Nested properties count.
        self.column("status", customProperties=[{"property": "personalData", "value": "none"}],
                    properties=[{"name": "reason"}])
        self.assertIn("schema[0].properties[6].properties[0]", self.check().stderr)

    def test_any_place_a_reader_looks_selects_the_table(self):
        self.column("customer_id", customProperties=[{"property": "personalData", "value": "direct"}])
        for name, serving, setup in (
            ("Ossie identifier", "acme-prod.commerce", lambda: None),
            ("servers", "acme-prod.commerce", lambda: self.properties(("bigqueryProject", "acme-prod"),
                                                                     ("bigqueryDataset", "other"))),
            ("custom properties", "acme-prod.agent_serving",
             lambda: self.properties(("bigqueryProject", "acme-prod"), ("bigqueryDataset", "agent_serving"))),
            ("dataset alone", "any-project.agent_serving", lambda: self.properties(("bigqueryDataset", "agent_serving"))),
        ):
            with self.subTest(name):
                self.setUp()
                self.column("customer_id", customProperties=[{"property": "personalData", "value": "direct"}])
                setup()
                self.serve({"maxPersonalData": "indirect", "datasets": [serving]})
                self.assertIn(("SL-SRV-002", "error", f"{CONTRACT}:schema[0].properties[1]: served from {serving}: "
                               "personalData direct is above the serving ceiling indirect"),
                              self.findings(self.check(), {"SL-SRV-002"}))
        self.setUp()
        self.serve({"maxPersonalData": "none", "datasets": ["acme-prod.agent_serving"]})
        result = self.check()
        self.assertEqual(self.findings(result, {"SL-SRV-001", "SL-SRV-002"}), [])
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_contract_without_coordinates_fails_while_serving(self):
        refunds = CONTRACT.with_name("refunds.odcs.yaml")
        doc = yaml.safe_load((self.estate / CONTRACT).read_text())
        doc.update(name="refunds", id="dataset:commerce/refunds")
        doc["schema"][0].update(name="refunds", physicalName="refunds")
        doc["servers"] = [{"server": "lake", "type": "postgres", "host": "db", "port": 5432, "database": "d", "schema": "s"}]
        (self.estate / refunds).write_text(yaml.safe_dump(doc, sort_keys=False))
        self.assertEqual(self.findings(self.check(), {"SL-SRV-001"}), [])
        self.serve({"maxPersonalData": "direct", "datasets": ["acme-prod.agent_serving"]})
        self.assertEqual(self.findings(self.check(), {"SL-SRV-001"}), [
            ("SL-SRV-001", "error", f"{refunds}:customProperties: declare bigqueryProject and bigqueryDataset, or an Ossie "
             "source identifier: without them a reader places this table in its own default dataset, which may be served"),
        ])

    def test_a_served_column_is_named_as_it_lives(self):
        self.column("status", customProperties=[{"property": "personalData", "value": "none"}])
        self.serve({"maxPersonalData": "indirect", "datasets": ["acme-prod.commerce"]})
        self.column("customer_id", name="raw_id", physicalName="customer_id")
        self.column("order_id", name="customer_id", physicalName="customer_id_hash")
        self.assertEqual([text.split(":", 2)[1] for _, _, text in self.findings(self.check(), {"SL-SRV-002"})],
                         ["schema[0].properties[0]", "schema[0].properties[1]"])
        self.setUp()
        self.column("status", customProperties=[{"property": "personalData", "value": "none"}])
        self.column("currency", name="ORDER_ID")
        self.serve({"maxPersonalData": "indirect", "datasets": ["acme-prod.commerce"]})
        self.assertEqual([text.split(":", 2)[1] for _, _, text in self.findings(self.check(), {"SL-SRV-002"})],
                         ["schema[0].properties[2]"])

    def test_a_served_contract_declares_all_its_columns(self):
        self.column("status", customProperties=[{"property": "personalData", "value": "none"}])
        self.serve({"maxPersonalData": "indirect", "datasets": ["acme-prod.commerce"]})
        self.edit(CONTRACT, lambda doc: doc["schema"][0].update(properties=[]))
        self.assertEqual(self.findings(self.check(), {"SL-SRV-002"}), [
            ("SL-SRV-002", "error", f"{CONTRACT}: served from acme-prod.commerce, but its columns are not all declared "
             "and named, so a reader could serve one no label covers")])

    def test_a_served_column_is_one_flat_scalar(self):
        none = [{"property": "personalData", "value": "none"}]
        nested = ("SL-SRV-002", "error", f"{CONTRACT}:schema[0].properties[6]: served from acme-prod.commerce: holds no "
                  "single flat scalar type, which an agent reader serves only; publish nested data as a flat view")
        for fields, expected in (
            ({"physicalType": "STRING"}, []),
            ({"physicalType": "NUMERIC(10, 2)"}, []),
            ({"physicalType": "BIGNUMERIC(38, 2)"}, []),
            # Parameters BigQuery does not allow.
            ({"physicalType": "NUMERIC(38, 2)"}, [nested]),
            ({"physicalType": "DECIMAL(9, 10)"}, [nested]),
            ({"physicalType": "STRING(9223372036854775808)"}, [nested]),
            ({"physicalType": "STRING", "properties": []}, [nested]),
            ({"physicalType": None, "logicalType": "string"}, []),
            # Containers, unknown types and anything declared inside are no flat scalar.
            ({"physicalType": "STRUCT<email STRING>"}, [nested]),
            ({"physicalType": "ARRAY<STRING>", "logicalType": "array"}, [nested]),
            ({"physicalType": "JSON"}, [nested]),
            ({"physicalType": "RANGE<DATE>"}, [nested]),
            ({"physicalType": "STRING invalid"}, [nested]),
            ({"physicalType": None, "logicalType": "number"}, [nested]),
            ({"physicalType": "STRING", "properties": [{"name": "email", "logicalType": "string",
                                                        "customProperties": none}]}, [nested]),
        ):
            with self.subTest(fields=fields):
                self.setUp()
                self.column("status", customProperties=none, **fields)
                if fields.get("physicalType") is None:
                    self.edit(CONTRACT, lambda doc: next(c for c in doc["schema"][0]["properties"]
                                                         if c["name"] == "status").pop("physicalType"))
                self.serve({"maxPersonalData": "indirect", "datasets": ["acme-prod.commerce"]})
                self.assertEqual(self.findings(self.check(), {"SL-SRV-002"}), expected)

    def test_a_reader_refuses_tables_that_differ_only_in_case(self):
        self.column("status", customProperties=[{"property": "personalData", "value": "none"}])
        doc = yaml.safe_load((self.estate / CONTRACT).read_text())
        doc.update(name="refunds", id="dataset:commerce/refunds")
        doc["schema"][0].update(name="refunds", physicalName="Orders")
        doc.pop("servers")
        doc["customProperties"].append({"property": "bigqueryProject", "value": "acme-prod"})
        doc["customProperties"].append({"property": "bigqueryDataset", "value": "commerce"})
        (self.estate / CONTRACT.with_name("refunds.odcs.yaml")).write_text(yaml.safe_dump(doc, sort_keys=False))
        self.assertEqual(self.findings(self.check(), {"SL-SRV-001"}), [])
        self.serve({"maxPersonalData": "direct", "datasets": ["acme-prod.commerce"]})
        self.assertEqual([text.split(":", 1)[0] for _, _, text in self.findings(self.check(), {"SL-SRV-001"})],
                         [str(CONTRACT), str(CONTRACT.with_name("refunds.odcs.yaml"))])
        # Placed by dataset alone, both live in the reader's default project.
        self.properties(("bigqueryDataset", "commerce"))
        self.edit(CONTRACT, lambda doc: doc.pop("servers"))
        self.edit(MODEL, lambda doc: doc["datasets"][0]["source"].update(identifier=["commerce", "orders"]))
        self.edit(CONTRACT.with_name("refunds.odcs.yaml"), lambda doc: doc.update(customProperties=[
            row for row in doc["customProperties"] if row["property"] != "bigqueryProject"]))
        self.assertEqual(len([text for _, _, text in self.findings(self.check(), {"SL-SRV-001"})
                              if "may be the table of" in text]), 2)
        # The default project may be the explicit one, so a dataset-only table collides with it too.
        self.edit(MODEL, lambda doc: doc["datasets"][0]["source"].update(identifier=["acme-prod", "commerce", "orders"]))
        self.assertEqual(len([text for _, _, text in self.findings(self.check(), {"SL-SRV-001"})
                              if "may be the table of" in text]), 2)
        # Spelled the same, a dataset-only table may still be the explicit one.
        self.edit(CONTRACT.with_name("refunds.odcs.yaml"), lambda doc: doc["schema"][0].update(physicalName="orders"))
        self.assertEqual(len([text for _, _, text in self.findings(self.check(), {"SL-SRV-001"})
                              if "may be the table of" in text]), 2)

    def test_a_reader_reads_only_mapping_forms(self):
        self.column("status", customProperties=[{"property": "personalData", "value": "none"}])
        self.properties(("bigqueryProject", "acme-prod"), ("bigqueryDataset", "commerce"))
        self.edit(MODEL, lambda doc: (doc["datasets"][0].update(source="acme-prod.commerce.orders"),
                                      doc["metrics"][0].update(ai_context="Show EUR for revenue")))
        self.assertEqual(self.findings(self.check(), {"SL-SRV-001"}), [])
        self.serve({"maxPersonalData": "direct", "datasets": ["acme-prod.commerce"]})
        self.assertEqual([text.split(":", 2)[1] for _, _, text in self.findings(self.check(), {"SL-SRV-001"})],
                         ["metrics[0].ai_context", "datasets[0].source"])

    def test_a_reader_matches_projects_case_aside(self):
        self.column("customer_id", customProperties=[{"property": "personalData", "value": "direct"}])
        self.column("status", customProperties=[{"property": "personalData", "value": "none"}])
        self.serve({"maxPersonalData": "indirect", "datasets": ["acme-prod.commerce"]})
        servers = yaml.safe_load((self.estate / CONTRACT).read_text())["servers"]
        self.edit(CONTRACT, lambda doc: doc.pop("servers"))
        self.edit(MODEL, lambda doc: doc["datasets"][0]["source"].update(identifier=["ACME-PROD", "commerce", "orders"]))
        self.assertEqual(len(self.findings(self.check(), {"SL-SRV-002"})), 1)
        self.properties(("bigqueryProject", "ACME-PROD"), ("bigqueryDataset", "commerce"))
        self.edit(MODEL, lambda doc: doc["datasets"][0]["source"].update(identifier=["commerce", "orders"]))
        self.assertEqual(len(self.findings(self.check(), {"SL-SRV-002"})), 1)
        # A server counts by its own project and dataset, whatever the table's physical name.
        self.properties()
        self.edit(CONTRACT, lambda doc: doc.update(servers=servers))
        self.edit(MODEL, lambda doc: doc["datasets"][0]["source"].update(identifier=["acme-prod", "archive", "orders"]))
        self.edit(CONTRACT, lambda doc: doc["schema"][0].update(physicalName="acme-prod.commerce.orders"))
        self.assertEqual(len(self.findings(self.check(), {"SL-SRV-002"})), 1)

    def test_a_reader_loads_files_outside_the_checked_layout(self):
        stray = [Path("contracts/commerce/views/customers.odcs.yaml"), Path("contracts/.drafts/customers.odcs.yaml"),
                 Path("semantic/drafts/commerce.ossie.yaml")]
        for path in stray:
            (self.estate / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(self.estate / (MODEL if path.suffixes[0] == ".ossie" else CONTRACT), self.estate / path)
        self.assertEqual(self.findings(self.check(), {"SL-SRV-001"}), [])
        self.column("status", customProperties=[{"property": "personalData", "value": "none"}])
        self.serve({"maxPersonalData": "direct", "datasets": ["acme-prod.commerce"]})
        self.assertEqual(sorted(text.split(":", 1)[0] for _, _, text in self.findings(self.check(), {"SL-SRV-001"})),
                         sorted(map(str, stray)))

    def test_a_reader_skips_linked_folders(self):
        shared = self.estate / "shared"
        shutil.move(self.estate / "contracts/commerce", shared)
        (self.estate / "contracts/commerce").symlink_to(shared)
        self.column("status", customProperties=[{"property": "personalData", "value": "none"}])
        self.serve({"maxPersonalData": "direct", "datasets": ["acme-prod.commerce"]})
        found = [text for _, _, text in self.findings(self.check(), {"SL-SRV-001", "SL-READ-004"})]
        self.assertIn(f"{CONTRACT}: an agent reader skips this file, as it reads no linked folder; move the file into "
                      "the estate", found)

    def test_a_reader_follows_a_linked_layer_folder(self):
        shared = self.estate / "shared"
        (shared / "contracts").mkdir(parents=True)
        shutil.move(self.estate / "contracts/commerce", shared / "contracts/commerce")
        (self.estate / "contracts").rmdir()
        (self.estate / "contracts").symlink_to("shared")
        (shared / "old.odcs.yaml").symlink_to("missing.odcs.yaml")
        self.serve({"maxPersonalData": "none", "datasets": ["acme-prod.commerce"]})
        self.assertEqual(sorted(text.split(":", 1)[0] for _, _, text in self.findings(self.check(), {"SL-SRV-001"})
                                if "an agent reader loads this file" in text),
                         ["contracts/contracts/commerce/orders.odcs.yaml", "contracts/old.odcs.yaml"])

    def test_a_contract_without_coordinates_is_still_checked_when_a_server_serves_it(self):
        self.edit(MODEL, lambda doc: doc["datasets"][0]["source"].update(identifier=["commerce", "orders"]))
        self.serve({"maxPersonalData": "direct", "datasets": ["acme-prod.commerce"]})
        self.assertEqual([code for code, *_ in self.findings(self.check(), {"SL-SRV-001", "SL-SRV-002"})],
                         ["SL-SRV-001", "SL-SRV-002"])

    def test_a_reader_parses_yaml_one_one(self):
        self.column("status", customProperties=[{"property": "personalData", "value": "none"}])
        self.serve({"maxPersonalData": "direct", "datasets": ["acme-prod.commerce"]})
        model = (self.estate / MODEL).read_text()
        (self.estate / MODEL).write_text(model.replace("  - name: orders ", "  - name: no ", 1).replace(
            "commerce, orders]", "commerce, no]", 1))
        self.assertIn(("SL-SRV-001", "error", f"{MODEL}:datasets[0].name: an agent reader parses this value as YAML 1.1, "
                       "which reads it differently; quote it"), self.findings(self.check(), {"SL-SRV-001"}))
        (self.estate / MODEL).write_text(model.replace("  - name: orders ", "  - name: 'no' ", 1))
        self.assertNotIn("YAML 1.1", self.check().stderr)
        # A value YAML 1.1 cannot read at all stops the reader.
        (self.estate / MODEL).write_text(model)
        self.column("placed_at", examples=["0000-00-00"])
        contract = (self.estate / CONTRACT).read_text().replace("'0000-00-00'", "0000-00-00")
        (self.estate / CONTRACT).write_text(contract)
        self.assertEqual([text.split(":", 1)[0] for _, _, text in self.findings(self.check(), {"SL-SRV-001"})
                          if "cannot parse" in text], [str(CONTRACT)])

    def test_each_served_file_is_read_once(self):
        """An export keeps the bytes the checks read, so no check may read a contract again."""
        from stringline import checker
        self.column("status", customProperties=[{"property": "personalData", "value": "none"}])
        self.serve({"maxPersonalData": "direct", "datasets": ["acme-prod.commerce"]})
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.estate)
        reads = []

        def read(path):
            reads.append(str(path))
            return Path(path).read_text()

        found, *_ = checker.check(checker.Estate(Path.cwd()), None, read=read)
        self.assertEqual([str(d) for d in found if d.severity == "error"], [])
        self.assertEqual([reads.count(str(path)) for path in (CONTRACT, MODEL)], [1, 1])

    def test_a_label_on_the_table_claims_no_more_than_the_ceiling(self):
        self.column("status", customProperties=[{"property": "personalData", "value": "none"}])
        self.serve({"maxPersonalData": "indirect", "datasets": ["acme-prod.commerce"]})
        self.edit(CONTRACT, lambda doc: doc["schema"][0].update(
            customProperties=[{"property": "personalData", "value": "direct"}]))
        self.assertEqual(self.findings(self.check(), {"SL-SRV-002"}), [
            ("SL-SRV-002", "error", f"{CONTRACT}:schema[0].customProperties[0]: served from acme-prod.commerce: "
             "personalData direct is above the serving ceiling indirect")])
        # Anywhere ODCS allows custom properties: here a column's enum entry.
        self.edit(CONTRACT, lambda doc: doc["schema"][0].pop("customProperties"))
        self.column("status", enum=[{"value": "x", "customProperties": [{"property": "personalData", "value": "direct"}]}])
        self.assertEqual([text.split(":", 2)[1] for _, _, text in self.findings(self.check(), {"SL-SRV-002"})],
                         ["schema[0].properties[6].enum[0].customProperties[0]"])

    def test_a_string_source_is_no_identifier(self):
        self.edit(MODEL, lambda doc: doc["datasets"][0].update(source="acme-prod.commerce.orders"))
        result = self.check()
        self.assertNotIn("SL-READ", result.stderr)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_invalid_serving(self):
        self.edit(Path("stringline.yaml"), lambda doc: doc.update(serving=None))
        self.assertEqual([code for code, *_ in self.findings(self.check(), {"SL-MAN-011"})], ["SL-MAN-011"])
        for serving in ({"maxPersonalData": "none"}, {"maxPersonalData": "low", "datasets": ["acme-prod.x"]},
                        {"maxPersonalData": "none", "datasets": []}, {"maxPersonalData": "none", "datasets": ["x"]},
                        {"maxPersonalData": "none", "datasets": ["acme-prod.x", "acme-prod.x"]}, ["acme-prod.x"]):
            with self.subTest(serving=serving):
                self.serve(serving)
                result = self.check()
                self.assertEqual(result.returncode, 1)
                self.assertEqual([code for code, *_ in self.findings(result, {"SL-MAN-011"})], ["SL-MAN-011"])

    def test_less_serving_needs_review(self):
        self.column("status", customProperties=[{"property": "personalData", "value": "none"}])
        self.serve({"maxPersonalData": "indirect", "datasets": ["acme-prod.commerce", "acme-prod.agent_serving"]})
        commit(self.estate)
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        for serving, message in (
            ({"maxPersonalData": "indirect", "datasets": ["acme-prod.commerce"]}, "stopped serving acme-prod.agent_serving"),
            ({"maxPersonalData": "direct", "datasets": ["acme-prod.commerce", "acme-prod.agent_serving"]},
             "raised maxPersonalData (indirect -> direct)"),
            (None, "stopped serving acme-prod.agent_serving"),
        ):
            with self.subTest(serving=serving):
                self.serve(serving)
                found = self.findings(self.check(), {"SL-EVO-014"})
                self.assertTrue(found and all(severity == "error" for _, severity, _ in found), found)
                self.assertIn(message, found[0][2])
                accepted = self.findings(self.check(reviewed=True), {"SL-EVO-014"})
                self.assertTrue(accepted and all(severity == "note" for _, severity, _ in accepted), accepted)


class MetricKeys(Fixture):
    def metric(self, **data):
        self.edit(MODEL, lambda doc: doc["metrics"][0]["nonportable_extensions"][0]["data"].update(data))

    def executable(self, sql="SUM(net_minor) / 100.0", **data):
        """An executable metric whose SQL reads bare, labelled columns, as a reader runs it."""
        self.metric(**{"executable": True, "date_field": "placed_at", **data})
        self.edit(MODEL, lambda doc: doc["metrics"][0]["expression"].update(sql=sql))

    def semantic(self, result):
        return [text.split(": ", 2)[-1] for _, _, text in self.findings(result, {"SL-SEM-003"})]

    def test_near_misses_of_reader_keys_warn_under_any_vendor(self):
        def extension(doc):
            doc["metrics"][0]["nonportable_extensions"].append({
                "vendor_name": "reader", "data": {"executble": True, "source_table": [], "date_feild": "day"}})
        self.edit(MODEL, extension)
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        warnings = self.findings(result, {"SL-SEM-006"})
        self.assertEqual(len(warnings), 3, result.stderr)
        for key, expected in (("executble", "executable"), ("source_table", "source_tables"), ("date_feild", "date_field")):
            self.assertIn(("SL-SEM-006", "warning", f"{MODEL}:metrics[0].nonportable_extensions[1].data.{key}: "
                           f"a reader ignores {key}; did you mean {expected}?"), warnings)
        self.edit(MODEL, lambda doc: doc["metrics"][0]["nonportable_extensions"].pop())
        self.metric(executable=False, execution_mode="local", source_table_id="daily", updated_at="day")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("SL-SEM-006", result.stderr)

    def test_a_near_miss_beside_a_reader_key_is_an_error(self):
        self.column("placed_at", physicalType="DATE")
        self.metric(executble=True, date_field="placed_at")
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("SL-SEM-006", result.stderr)
        self.assertNotIn("warning: SL-SEM-006", result.stderr)

    def test_an_exact_reader_key_anywhere_on_the_metric_prevents_a_suggestion(self):
        self.metric(executable=False, source_table="orders")
        self.edit(MODEL, lambda doc: doc["metrics"][0]["nonportable_extensions"].append({
            "vendor_name": "reader", "data": {"source_tables": ["acme-prod.commerce.orders"], "executble": True}}))
        result = self.check()
        self.assertNotIn("SL-SEM-006", result.stderr)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_only_executable_metrics_need_a_description(self):
        self.column("placed_at", physicalType="DATE", logicalType="date")
        self.executable()
        self.edit(MODEL, lambda doc: doc["metrics"][0].pop("description"))
        for description in (None, "   ", "Net revenue in euros."):
            with self.subTest(description=description):
                if description is not None:
                    self.edit(MODEL, lambda doc: doc["metrics"][0].update(description=description))
                result = self.check()
                self.assertEqual(result.returncode, int(not (description or "").strip()), result.stderr)
                if result.returncode:
                    self.assertIn("SL-SEM-007 semantic/commerce.ossie.yaml:metrics[0].description", result.stderr)
        self.metric(executable=False)
        self.edit(MODEL, lambda doc: doc["metrics"][0].pop("description"))
        self.assertEqual(self.check().returncode, 0)

    def test_a_missing_metric_owner_names_the_key_and_expected_id(self):
        self.edit(MODEL, lambda doc: doc["metrics"][0]["nonportable_extensions"][0]["data"].pop("owner"))
        self.assertIn("data.owner: missing owner; expected group:default/<name> or user:default/<name>", self.check().stderr)
        for blank in (None, "", "  "):
            with self.subTest(owner=blank):
                self.metric(owner=blank)
                self.assertIn("data.owner: missing owner", self.check().stderr)
        self.metric(owner="commerce")
        self.assertIn("data.owner: invalid reference", self.check().stderr)
        self.metric(owner="group:default/commerce")
        self.assertEqual(self.check().returncode, 0)

    def test_literal_zero_divisors_are_checked_after_parsing(self):
        from stringline.metric_sql import metric_columns
        self.column("placed_at", physicalType="DATE", logicalType="date")
        for sql in ("SUM(net_minor) / 0", "SUM(net_minor / (-0.00e3))", "SUM(net_minor) / -((00))",
                    "SUM(net_minor) / 0.", "SUM(net_minor) / .0", "SUM(net_minor) / (-.0e-2)"):
            with self.subTest(sql=sql):
                self.assertEqual(metric_columns(sql), ["net_minor"])
                self.executable(sql)
                self.assertEqual(self.sql_findings(), (1, [("error", "executable metric net_revenue divides by literal zero")]))
        for sql in ("SUM(net_minor) / 0.1", "SUM(net_minor) / (0 + 1)", "SUM(net_minor) / COUNT(*)",
                    "SUM(net_minor) / NULLIF(COUNT(*), 0)", "COUNTIF(currency = '/ 0')", "SUM(net_minor) / 1e-500"):
            with self.subTest(sql=sql):
                self.executable(sql)
                self.assertEqual(self.sql_findings(), (0, []))
        self.executable("SUM(net_minor) / 0", executable=False)
        self.assertEqual(self.sql_findings(), (0, []))

    def test_an_executable_metric_resolves_against_its_contract(self):
        self.executable()
        self.assertEqual(self.semantic(self.check()),
                         ["date_field placed_at of dataset:commerce/orders is TIMESTAMP, not DATE"])
        self.column("placed_at", physicalType="DATE", logicalType="date")
        result = self.check()
        self.assertEqual(self.semantic(result), [])
        self.assertEqual(result.returncode, 0, result.stderr)
        # A logical type counts only without a physical type.
        self.column("placed_at", physicalType="TIMESTAMP")
        self.assertEqual(len(self.semantic(self.check())), 1)
        self.edit(CONTRACT, lambda doc: next(c for c in doc["schema"][0]["properties"]
                                             if c["name"] == "placed_at").pop("physicalType"))
        self.assertEqual(self.semantic(self.check()), [])

    def sql_findings(self, code="SL-SEM-004"):
        result = self.check()
        return result.returncode, [(severity, text.split(": ", 1)[-1]) for _, severity, text in self.findings(result, {code})]

    def test_an_executable_metric_runs_only_allowed_sql(self):
        self.column("placed_at", physicalType="DATE", logicalType="date")
        for sql, expected in (
            ("SUM(net_minor)", []),
            ("SUM(IF(currency = 'EUR', net_minor, 0))", []),
            ("SUM(net_minor * RAND())", ["executable metric net_revenue: RAND() is not allowed"]),
            ("SUM(orders.net_minor)", ["executable metric net_revenue: the qualified column orders.net_minor is not allowed; "
                                       "write the bare column name"]),
            ("SUM(nett_minor)", ["executable metric net_revenue reads nett_minor, which is not a column of "
                                 "dataset:commerce/orders"]),
            ("COUNTIF(status = 'paid')", ["executable metric net_revenue reads status, which has no personalData label in "
                                          "dataset:commerce/orders; a reader serves no unlabelled column"]),
        ):
            with self.subTest(sql=sql):
                self.executable(sql)
                self.assertEqual(self.sql_findings(), (int(bool(expected)), [("error", text) for text in expected]))
        # A metric no reader runs may use any SQL.
        self.executable("SUM(orders.net_minor * RAND())", executable=False)
        self.assertEqual(self.sql_findings(), (0, []))

    def test_an_executable_metric_uses_a_column_as_its_type_allows(self):
        self.column("placed_at", physicalType="DATE", logicalType="date")
        for sql, name, what, kind in (
            ("SUM(currency)", "currency", "a number", "STRING"),
            ("SUM((currency))", "currency", "a number", "STRING"),
            ("ROUND(AVG(net_minor * currency), 2)", "currency", "a number", "STRING"),
            ("COUNTIF(net_minor)", "net_minor", "a condition", "INT64"),
            ("COUNTIF(net_minor > 0 AND currency)", "currency", "a condition", "STRING"),
            ("SUM(IF(placed_at, net_minor, 0))", "placed_at", "a condition", "DATE"),
        ):
            with self.subTest(sql=sql):
                self.executable(sql)
                self.assertEqual(self.sql_findings()[1], [("error", f"executable metric net_revenue uses {name} as {what}, "
                                                           f"but it is {kind} in dataset:commerce/orders")])
        for sql in ("COUNT(currency)", "MAX(currency)", "COUNTIF(currency = 'EUR')", "COUNTIF(placed_at > placed_at - 7)"):
            with self.subTest(sql=sql):
                self.executable(sql)
                self.assertEqual(self.sql_findings(), (0, []))
        self.column("currency", physicalType="BOOL")
        self.executable("COUNTIF(currency)")
        self.assertEqual(self.sql_findings(), (0, []))

    def test_an_executable_metric_needs_portable_sql(self):
        self.column("placed_at", physicalType="DATE", logicalType="date")
        self.executable()
        self.edit(MODEL, lambda doc: doc["metrics"][0].update(expression={"nonportable_dialects": [
            {"dialect": "BIGQUERY", "expression": "SUM(net_minor)"}]}))
        self.assertEqual(self.sql_findings(), (1, [("error", "executable metric net_revenue: it has no expression.sql")]))

    def test_an_executable_metric_reads_columns_as_they_are_named(self):
        self.column("placed_at", physicalType="DATE", logicalType="date")
        self.executable("SUM(tax_minor)")
        self.column("tax_minor", physicalName="tax")
        self.assertEqual(self.sql_findings()[1], [("error", "executable metric net_revenue reads tax_minor, whose physicalName "
                         "in dataset:commerce/orders is tax; a reader queries the name, so they must match")])

    def test_a_dimension_must_be_usable(self):
        self.column("placed_at", physicalType="DATE", logicalType="date", semanticType="dimension")
        self.column("currency", semanticType="dimension")
        self.column("customer_id", semanticType="dimension")
        self.column("status", semanticType="dimension")
        self.column("net_minor", semanticType="dimension", physicalType="FLOAT64")
        # Without an executable metric, semanticType is documentation.
        self.assertEqual(self.sql_findings("SL-SEM-005"), (0, []))
        self.executable()
        prefix = "dimension {} cannot filter or split a metric: its "
        self.assertEqual(self.sql_findings("SL-SEM-005"), (0, [("warning", prefix.format(name) + why) for name, why in (
            ("customer_id", "personalData is indirect, not none"),
            ("net_minor", "type is FLOAT64, not STRING, INT64, BOOL or DATE"),
            ("status", "personalData is unassessed, not none"))]))

    def test_a_dimension_type_may_be_an_alias(self):
        self.column("placed_at", physicalType="DATE", logicalType="date")
        self.executable()
        for kind, usable in (("BIGINT", True), ("integer", True), ("STRING(20)", True), ("STRING(0)", False),
                             ("INT64(3)", False), ("DATE(", False), ("ARRAY<STRING>", False)):
            with self.subTest(kind=kind):
                self.column("net_minor", semanticType="dimension", physicalType=kind)
                self.assertEqual(self.sql_findings("SL-SEM-005")[1] == [], usable)

    def test_two_contracts_of_one_table_leave_its_columns_to_the_reader(self):
        self.column("placed_at", physicalType="DATE", logicalType="date")
        self.executable("SUM(nett_minor)")
        self.assertEqual(self.sql_findings()[0], 1)
        self.properties(("bigqueryProject", "acme-prod"), ("bigqueryDataset", "commerce"))
        doc = yaml.safe_load((self.estate / CONTRACT).read_text())
        doc.update(id="dataset:commerce/archive", name="archive")
        doc["schema"][0].update(name="archive", physicalName="orders")
        (self.estate / CONTRACT.with_name("archive.odcs.yaml")).write_text(yaml.safe_dump(doc, sort_keys=False))
        self.assertEqual(self.sql_findings()[1], [])

    def test_metric_keys(self):
        self.column("placed_at", physicalType="DATE")
        for data, expected in (
            ({"executable": "yes"}, ["executable must be true or false"]),
            ({"executable": "TRUE"}, ["an executable metric needs date_field"]),
            ({"date_field": ""}, ["date_field must name a column"]),
            ({"date_field": "missing"}, ["date_field missing is not a column of dataset:commerce/orders"]),
            ({"source_tables": "acme-prod.commerce.orders"}, ["source_tables must list table names"]),
            ({"source_tables": ["acme-prod.commerce.missing"]},
             ["source table acme-prod.commerce.missing is no contract's table; name it project.dataset.table as its "
              "Ossie identifier or bigqueryProject and bigqueryDataset place it"]),
            ({"source_tables": ["acme-prod.commerce.orders", "acme-prod.commerce.orders"], "executable": True,
              "date_field": "placed_at"}, ["an executable metric reads exactly one source table, not 2"]),
            ({"source_tables": ["acme-prod.commerce.orders"], "executable": True, "date_field": "PLACED_AT"}, []),
            # A reader lowercases the project, then falls back to the name case aside; a name has three parts.
            ({"source_tables": ["ACME-PROD.commerce.orders", "acme-prod.commerce.ORDERS"]}, []),
            ({"source_tables": ["acme-prod.commerce.commerce.orders"]},
             ["source table acme-prod.commerce.commerce.orders is no contract's table; name it project.dataset.table as "
              "its Ossie identifier or bigqueryProject and bigqueryDataset place it"]),
        ):
            with self.subTest(data=data):
                self.setUp()
                self.column("placed_at", physicalType="DATE")
                self.metric(**data)
                self.assertEqual(self.semantic(self.check()), expected)

    def test_an_executable_metric_reads_a_plain_table(self):
        self.column("placed_at", physicalType="DATE")
        self.edit(MODEL, lambda doc: doc["datasets"][0]["source"].update(identifier=["acme-prod", "commerce", "orders_*"]))
        self.metric(executable=True, date_field="placed_at")
        self.assertEqual(self.semantic(self.check()), [
            "an executable metric reads a plain BigQuery table, not acme-prod.commerce.orders_*"])

    def test_an_executable_metric_is_runnable_by_the_reader(self):
        self.column("placed_at", physicalType="DATE")
        self.metric(executable=True, date_field="placed_at")
        self.assertEqual(self.semantic(self.check()), [])
        # Checked as the contract spells it: an upper-case project is no plain name.
        self.edit(MODEL, lambda doc: doc["datasets"][0]["source"].update(identifier=["ACME-PROD", "commerce", "orders"]))
        self.assertEqual(self.semantic(self.check()), [
            "an executable metric reads a plain BigQuery table, not ACME-PROD.commerce.orders"])
        self.edit(MODEL, lambda doc: doc["datasets"][0]["source"].update(identifier=["acme-prod", "commerce", "orders"]))
        # Run only inside the served datasets.
        self.column("status", customProperties=[{"property": "personalData", "value": "none"}])
        self.serve({"maxPersonalData": "direct", "datasets": ["acme-prod.agent_serving"]})
        self.assertEqual(self.semantic(self.check()), [
            "executable metric source acme-prod.commerce.orders is outside serving.datasets"])
        self.serve(None)
        # Run by its exact name, so no other metric may share it.
        self.edit(MODEL, lambda doc: doc["metrics"].append({**doc["metrics"][0], "name": "NET_REVENUE",
                                                           "nonportable_extensions": []}))
        self.assertEqual(self.semantic(self.check()), [
            "executable metric net_revenue shares its name or ID with another metric, case aside; a reader runs it by "
            "that name"])

    def test_a_date_field_is_named_as_it_lives(self):
        self.column("placed_at", physicalType="DATE", name="order_day", physicalName="placed_at")
        self.metric(executable=True, date_field="order_day")
        self.assertEqual(self.semantic(self.check()), [
            "date_field order_day of dataset:commerce/orders has physicalName placed_at; a reader filters on the name, "
            "so they must match"])

    def test_a_date_field_needs_a_source_table(self):
        self.edit(MODEL, lambda doc: doc["datasets"][0]["source"].update(identifier=["commerce", "orders"]))
        self.metric(date_field="missing")
        self.assertEqual(self.semantic(self.check()), [
            "date_field missing has no source table to check it against; list source_tables or give the model's "
            "datasets three-part identifiers"])

    def test_a_required_partition_filter_is_the_date_field(self):
        self.column("placed_at", physicalType="DATE")
        self.executable()
        self.properties(("partitionField", "order_id"), ("requirePartitionFilter", "true"))
        self.assertEqual(self.semantic(self.check()), [
            "dataset:commerce/orders requires a partition filter on order_id, not date_field placed_at"])
        self.properties(("partitionField", "placed_at"), ("requirePartitionFilter", True))
        result = self.check()
        self.assertEqual(self.semantic(result), [])
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_partition_properties(self):
        for pairs, expected in (
            ((("requirePartitionFilter", "yes"),), "requirePartitionFilter must be true or false"),
            ((("requirePartitionFilter", True),), "requirePartitionFilter needs partitionField"),
            ((("partitionField", "missing"),), "partitionField 'missing' is not a column of this contract"),
            ((("bigqueryDataset", "a"), ("bigqueryDataset", "b")), "repeats bigqueryDataset; a reader takes the first"),
            ((("bigqueryProject", ""),), "bigqueryProject must be a non-empty string"),
        ):
            with self.subTest(pairs=pairs):
                self.setUp()
                self.properties(*pairs)
                found = self.findings(self.check(), {"SL-CON-007"})
                self.assertEqual(len(found), 1, found)
                self.assertTrue(found[0][2].endswith(expected), found)


if __name__ == "__main__":
    unittest.main()
