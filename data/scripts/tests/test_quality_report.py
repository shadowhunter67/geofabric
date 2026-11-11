"""Offline tests for deterministic shard quality reports."""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).parents[1]))

import quality_report


class QualityReportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.gettempdir()) / f"geofabric-wp6e-{uuid.uuid4().hex}"
        cls.root.mkdir()
        connection = duckdb.connect()
        try:
            try:
                connection.execute("LOAD spatial")
            except Exception as error:
                raise unittest.SkipTest(f"DuckDB spatial extension unavailable offline: {error}")
        finally:
            connection.close()

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "root") and cls.root.exists():
            shutil.rmtree(cls.root)

    def make_dataset(self, name, shards):
        dataset_dir = self.root / name
        dataset_dir.mkdir()
        connection = duckdb.connect()
        connection.execute("LOAD spatial")
        partitions = []
        try:
            for index, values_sql in enumerate(shards):
                shard_id = f"q{index}"
                path = dataset_dir / f"{shard_id}.parquet"
                connection.execute(
                    "CREATE OR REPLACE TABLE features(id VARCHAR, geometry GEOMETRY, "
                    "bbox STRUCT(xmin DOUBLE, ymin DOUBLE, xmax DOUBLE, ymax DOUBLE), "
                    "height DOUBLE, surface VARCHAR)"
                )
                connection.execute("INSERT INTO features " + values_sql)
                connection.execute("COPY features TO ? (FORMAT parquet)", [str(path)])
                bounds = connection.execute(
                    "SELECT min(bbox.xmin), min(bbox.ymin), max(bbox.xmax), max(bbox.ymax), count(*) FROM features"
                ).fetchone()
                partitions.append({
                    "id": shard_id,
                    "url": f"{name}/{shard_id}.parquet",
                    "rows": bounds[4],
                    "bytes": path.stat().st_size,
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "bbox": list(bounds[:4]),
                })
        finally:
            connection.close()
        manifest = {
            "schema": 3,
            "dataset": name,
            "data_version": "test-v1",
            "partition_scheme": "synthetic",
            "rows": sum(part["rows"] for part in partitions),
            "partitions": partitions,
        }
        (dataset_dir / "partitions.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        return dataset_dir

    def test_clean_dataset_exact_counts_null_attributes_and_determinism(self):
        dataset = self.make_dataset("clean", [
            "SELECT * FROM (VALUES "
            "('a', ST_Point(101.0, 10.0), {'xmin':101.0,'ymin':10.0,'xmax':101.0,'ymax':10.0}, NULL, NULL),"
            "('b', ST_Point(102.0, 11.0), {'xmin':102.0,'ymin':11.0,'xmax':103.0,'ymax':11.0}, 3.0, NULL),"
            "('c', ST_Point(104.0, 12.0), {'xmin':104.0,'ymin':12.0,'xmax':106.0,'ymax':12.0}, NULL, 'paved')"
            ") t(id, geometry, bbox, height, surface)"
        ])
        report = quality_report.build_report(dataset)
        self.assertEqual(report["verdict"], "ok")
        self.assertEqual(report["reasons"], [])
        self.assertEqual((report["rows"], report["distinct_ids"], report["duplicate_ids"]), (3, 3, 0))
        self.assertEqual(report["nulls"]["id"], 0)
        self.assertEqual(report["nulls"]["geometry"], 0)
        self.assertEqual(report["nulls"]["bbox_members"]["total"], 0)
        self.assertEqual(report["geometry_types"], [{"type": "POINT", "count": 3}])
        nulls = {item["column"]: (item["count"], item["share"]) for item in report["nulls"]["other_columns"]}
        self.assertEqual(nulls, {"height": (2, 2 / 3), "surface": (2, 2 / 3)})
        self.assertEqual(report["feature_extent_deg"], {"p50": 1.0, "p95": 1.9, "p99": 1.98, "max": 2.0})
        first = self.root / "first.json"
        second = self.root / "second.json"
        quality_report.write_report(report, first)
        quality_report.write_report(quality_report.build_report(dataset), second)
        self.assertEqual(first.read_bytes(), second.read_bytes())

    def test_duplicates_nulls_invalid_and_outlier(self):
        dataset = self.make_dataset("problems", [
            "SELECT * FROM (VALUES "
            "('duplicate', ST_Point(105,10), {'xmin':105.0,'ymin':10.0,'xmax':105.0,'ymax':10.0}, NULL, NULL),"
            "('bow', ST_GeomFromText('POLYGON((105 10,107 12,105 12,107 10,105 10))'), {'xmin':105.0,'ymin':10.0,'xmax':107.0,'ymax':12.0}, NULL, NULL)"
            ") t(id, geometry, bbox, height, surface)",
            "SELECT * FROM (VALUES "
            "('duplicate', ST_Point(106,11), {'xmin':106.0,'ymin':11.0,'xmax':106.0,'ymax':11.0}, NULL, NULL),"
            "(NULL, ST_Point(107,12), {'xmin':107.0,'ymin':12.0,'xmax':107.0,'ymax':12.0}, NULL, NULL),"
            "('null-geometry', NULL, {'xmin':108.0,'ymin':13.0,'xmax':108.0,'ymax':13.0}, NULL, NULL),"
            "('world', ST_GeomFromText('POLYGON((0 7,180 7,180 8,0 8,0 7))'), {'xmin':0.0,'ymin':7.0,'xmax':180.0,'ymax':8.0}, NULL, NULL)"
            ") t(id, geometry, bbox, height, surface)"
        ])
        report = quality_report.build_report(dataset)
        self.assertEqual(report["duplicate_ids"], 2)  # one repeated id plus one NULL id
        self.assertEqual(report["duplicate_id_samples"], ["duplicate"])
        self.assertEqual(report["nulls"]["id"], 1)
        self.assertEqual(report["nulls"]["geometry"], 1)
        self.assertEqual(report["invalid_geometries"], 1)
        self.assertEqual(report["features_outside_vietnam_sanity_box"], 1)
        self.assertEqual(report["features_over_5_degrees"], 1)
        self.assertEqual(report["largest_feature"], {"id": "world", "bbox": [0.0, 7.0, 180.0, 8.0], "extent_deg": 180.0})
        self.assertEqual(report["verdict"], "attention")
        self.assertIn("features outside Vietnam sanity box", report["reasons"])

    def test_tampered_shard_integrity_causes_cli_failure(self):
        dataset = self.make_dataset("tampered", [
            "SELECT 'a', ST_Point(101,10), {'xmin':101.0,'ymin':10.0,'xmax':101.0,'ymax':10.0}, NULL::DOUBLE, NULL::VARCHAR"
        ])
        shard = dataset / "q0.parquet"
        connection = duckdb.connect()
        try:
            connection.execute("LOAD spatial")
            connection.execute("CREATE TABLE replacement AS SELECT * FROM read_parquet(?)", [str(shard)])
            connection.execute("COPY replacement TO ? (FORMAT parquet, COMPRESSION uncompressed)", [str(shard)])
        finally:
            connection.close()
        report = quality_report.build_report(dataset)
        self.assertFalse(report["integrity"]["sha256_ok"])
        self.assertEqual(report["integrity"]["sha256_failed_shards"], ["q0"])
        output = self.root / "tampered-report.json"
        self.assertEqual(quality_report.main(["--dataset-dir", str(dataset), "--out", str(output)]), 1)
        self.assertTrue(output.is_file())

    def test_wkb_blob_geometry_is_supported(self):
        dataset = self.make_dataset("wkb", [
            "SELECT 'a', ST_Point(101,10), {'xmin':101.0,'ymin':10.0,'xmax':101.0,'ymax':10.0}, NULL::DOUBLE, NULL::VARCHAR"
        ])
        shard = dataset / "q0.parquet"
        connection = duckdb.connect()
        try:
            connection.execute("LOAD spatial")
            connection.execute(
                "CREATE TABLE as_wkb AS SELECT id, ST_AsWKB(geometry) geometry, bbox, height, surface FROM read_parquet(?)",
                [str(shard)],
            )
            connection.execute("COPY as_wkb TO ? (FORMAT parquet)", [str(shard)])
        finally:
            connection.close()
        manifest_path = dataset / "partitions.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["partitions"][0]["bytes"] = shard.stat().st_size
        manifest["partitions"][0]["sha256"] = hashlib.sha256(shard.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        report = quality_report.build_report(dataset)
        self.assertEqual(report["geometry_types"], [{"type": "POINT", "count": 1}])
        self.assertEqual(report["invalid_geometries"], 0)


if __name__ == "__main__":
    unittest.main()
