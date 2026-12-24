"""The shared cases of the SQL an executable metric may use. An agent reader runs the same file against its parser."""
import json
from pathlib import Path
import unittest

from stringline.metric_sql import metric_columns

CASES = json.loads((Path(__file__).resolve().parents[1] / "conformance/metric-sql.json").read_text(encoding="utf-8"))["cases"]


class MetricSQL(unittest.TestCase):
    def test_shared_cases(self):
        for case in CASES:
            with self.subTest(sql=case["sql"]):
                if case["accepted"]:
                    self.assertEqual(metric_columns(case["sql"]), case["columns"])
                else:
                    with self.assertRaises(ValueError) as refused:
                        metric_columns(case["sql"])
                    self.assertIn(case.get("refused", ""), str(refused.exception))

    def test_cases_are_distinct(self):
        self.assertEqual(len({case["sql"] for case in CASES}), len(CASES))

    def test_every_function_checks_its_number_of_arguments(self):
        for name, least, most in (("SUM", 1, 1), ("COUNT", 1, 1), ("COUNTIF", 1, 1), ("MIN", 1, 1), ("MAX", 1, 1),
                                  ("AVG", 1, 1), ("SAFE_DIVIDE", 2, 2), ("NULLIF", 2, 2), ("IFNULL", 2, 2), ("ABS", 1, 1),
                                  ("COALESCE", 1, 9), ("ROUND", 1, 2), ("IF", 3, 3)):
            for given in range(5):
                call = f"{name}({', '.join(['a', '2', '3', '4'][:given])})"
                sql = call if name in ("SUM", "COUNT", "COUNTIF", "MIN", "MAX", "AVG") else f"SUM({call})"
                with self.subTest(sql=sql):
                    if least <= given <= most:
                        self.assertEqual(metric_columns(sql), ["a"])
                    else:
                        self.assertRaises(ValueError, metric_columns, sql)

    def test_no_text_crashes_the_parser(self):
        # Every prefix of every case, so a half-typed metric is refused and never raises anything else.
        for sql in {case["sql"][:end] for case in CASES for end in range(len(case["sql"]))}:
            try:
                metric_columns(sql)
            except ValueError:
                pass
        with self.assertRaises(ValueError):
            metric_columns("SUM(" + "(" * 5000 + "a" + ")" * 5000 + ")")


if __name__ == "__main__":
    unittest.main()
