from datetime import date
import os
import unittest
from unittest.mock import patch

from pipeline import catalog, kpi, ops, quality


class QualityTests(unittest.TestCase):
    def test_tolerance_and_severity(self):
        exact = quality.Check("a", "", "", tolerance=0.0)
        money = quality.Check("b", "", "", tolerance=0.01)
        soft = quality.Check("c", "", "", severity="warn")
        self.assertEqual(quality.evaluate(exact, 3, 3), "pass")
        self.assertEqual(quality.evaluate(exact, 3, 4), "fail")
        self.assertEqual(quality.evaluate(money, 10.005, 10), "pass")
        self.assertEqual(quality.evaluate(soft, 1, 0), "warn")

    def test_missing_value_is_not_a_pass(self):
        check = quality.Check("a", "", "")
        self.assertEqual(quality.evaluate(check, None, 0), "fail")

    def test_check_names_are_unique_task_ids(self):
        names = [c.name for c in quality.CHECKS]
        self.assertEqual(len(names), len(set(names)))
        for name in names:
            self.assertRegex(name, r"^[a-z_]+$")


class SchemaTests(unittest.TestCase):
    def test_layer_schema_follows_dbt_schema(self):
        with patch.dict(os.environ, {"DBT_SCHEMA": "ci"}):
            self.assertEqual(ops.schema("platinum"), "ci_platinum")

    def test_rejects_unsafe_schema(self):
        with patch.dict(os.environ, {"DBT_SCHEMA": "x; drop table y"}):
            with self.assertRaises(ValueError):
                ops.schema("gold")


class KpiTests(unittest.TestCase):
    def test_zscore_against_history(self):
        mean, z = kpi.score([10, 12, 8, 10], 20)
        self.assertEqual(mean, 10)
        self.assertGreater(z, kpi.Z_THRESHOLD)

    def test_short_history_has_no_score(self):
        self.assertEqual(kpi.score([5], 9), (None, None))

    def test_message_flags_anomalies_only(self):
        results = [
            {
                "label": "Orders",
                "format": "{:,.0f}",
                "value": 90,
                "baseline": 30,
                "zscore": 4.2,
                "is_anomaly": True,
            },
            {
                "label": "Sessions",
                "format": "{:,.0f}",
                "value": None,
                "baseline": None,
                "zscore": None,
                "is_anomaly": False,
            },
        ]
        text = kpi.message(date(2015, 3, 1), results)
        self.assertIn("2015-03-01", text)
        self.assertIn("Orders: 90 (28-day avg 30) :warning: z=+4.2", text)
        self.assertIn("Sessions: no data", text)


class CoverageTests(unittest.TestCase):
    def test_counts_real_columns_and_tests(self):
        manifest = {
            "metadata": {"project_name": "p"},
            "nodes": {
                "model.p.a": {
                    "resource_type": "model",
                    "package_name": "p",
                    "description": "Table A",
                    "columns": {"id": {"description": "Key"}},
                },
                "model.p.b": {
                    "resource_type": "model",
                    "package_name": "p",
                    "description": "",
                    "columns": {},
                },
                "test.p.t1": {
                    "resource_type": "test",
                    "package_name": "p",
                    "depends_on": {"nodes": ["model.p.a"]},
                },
            },
            "sources": {},
        }
        catalog_json = {
            "nodes": {"model.p.a": {"columns": {"ID": {}, "extra": {}}}},
            "sources": {},
        }
        rows = {r["resource_type"]: r for r in catalog.coverage(manifest, catalog_json)}
        self.assertEqual(
            rows["model"],
            {
                "resource_type": "model",
                "total": 2,
                "documented": 1,
                "columns_total": 2,
                "columns_documented": 1,
                "tests": 1,
            },
        )
        self.assertEqual(rows["source"]["total"], 0)


if __name__ == "__main__":
    unittest.main()
