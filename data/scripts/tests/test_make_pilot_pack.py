from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import unittest
import uuid
from pathlib import Path

import duckdb


ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "data/scripts"))
import make_pilot_pack as pilot


class MakePilotPackTests(unittest.TestCase):
    def setUp(self):
        self.root = ROOT / f".wp6d-test-{uuid.uuid4().hex}"
        self.root.mkdir()
        self.build = self.root / "build"
        self.stage = self.root / "stage"
        self.out = self.root / "out"
        self.regions = self.root / "regions.json"
        self.regions.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "overture_release": "2026-09-23.1",
                    "regions": {"first": [105.0, 10.0, 106.0, 11.0], "second": [107.0, 12.0, 108.0, 13.0]},
                }
            ),
            encoding="utf-8",
        )
        self.make_dataset("overture_buildings", "q030", 105.1, 10.1)
        self.make_dataset("overture_places", "q032", 107.1, 12.1)

    def tearDown(self):
        shutil.rmtree(self.root)

    def make_dataset(self, dataset: str, leaf: str, x: float, y: float):
        directory = self.build / dataset
        directory.mkdir(parents=True)
        path = directory / f"{leaf}.parquet"
        connection = duckdb.connect()
        try:
            connection.execute("LOAD spatial")
            connection.execute(
                "CREATE TABLE shard AS SELECT 'feature-1'::VARCHAR AS id, "
                "ST_Point(?, ?) AS geometry, "
                "struct_pack(xmin := ?, ymin := ?, xmax := ?, ymax := ?) AS bbox",
                [x, y, x, y, x + 0.01, y + 0.01],
            )
            connection.execute(f"COPY shard TO '{path.as_posix()}' (FORMAT parquet)")
        finally:
            connection.close()
        size = path.stat().st_size
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        bbox = [x, y, x + 0.01, y + 0.01]
        manifest = {
            "schema": 3,
            "dataset": dataset,
            "data_version": "v-test-2",
            "partition_scheme": "adaptive-quadtree-v1",
            "min_zoom": 9,
            "rows": 1,
            "bbox": bbox,
            "partitions": [
                {
                    "id": leaf,
                    "bbox": bbox,
                    "url": f"{dataset}/{leaf}.parquet",
                    "bytes": size,
                    "sha256": digest,
                    "format": "GeoParquet",
                    "crs": "OGC:CRS84",
                    "rows": 1,
                    "license": "ODbL-1.0",
                    "source_release": "2026-09-23.1",
                    "kind": "regular",
                    "density": 10000.0,
                }
            ],
        }
        (directory / "partitions.json").write_text(json.dumps(manifest), encoding="utf-8")

    @staticmethod
    def fake_ir(paths):
        return {
            dataset: {
                "op": "source",
                "format": "geo_parquet",
                "schema": {"fields": [], "geometry_columns": []},
                "statistics": {
                    "bbox": {"crs": "ogc_crs84", "min_x": 0, "min_y": 0, "max_x": 1, "max_y": 1},
                    "row_count": 1,
                    "row_groups": 1,
                    "total_bytes": path.stat().st_size,
                },
                "uri": str(path),
            }
            for dataset, path in paths.items()
        }

    def args(self, **changes):
        values = {
            "build": self.build,
            "stage": self.stage,
            "out": self.out,
            "mode": "local",
            "base_url": "http://127.0.0.1:8890/pilot/",
            "commit": None,
            "regions": self.regions,
            "repo": ROOT,
            "built_at": None,
            "overwrite": False,
            "no_rust": False,
            "bundle_manifests": False,
        }
        values.update(changes)
        return argparse.Namespace(**values)

    def run_pack(self, **changes):
        return pilot.make_pack(self.args(**changes), ir_source_fn=self.fake_ir)

    def test_staging_pack_catalog_and_sources(self):
        pack = self.run_pack()
        self.assertEqual(set(pack["datasets"]), {"overture_buildings", "overture_places"})
        self.assertEqual(pack["files"], {})
        for dataset, entry in pack["datasets"].items():
            staged = self.stage / "v-test-2" / dataset / "partitions.json"
            manifest = json.loads(staged.read_text(encoding="utf-8"))
            shard = manifest["partitions"][0]
            original = self.build / dataset / f"{shard['id']}.parquet"
            copied = self.stage / "v-test-2" / dataset / f"{shard['id']}.parquet.zip"
            self.assertEqual(copied.read_bytes(), original.read_bytes())
            self.assertIn("/v-test-2/", shard["url"])
            self.assertEqual(entry["sha256"], hashlib.sha256(staged.read_bytes()).hexdigest())
            self.assertEqual(entry["bytes"], staged.stat().st_size)
        catalog = json.loads((self.out / "catalog.json").read_text(encoding="utf-8"))
        self.assertNotIn("Vietnam", json.dumps([d["coverage"] for d in catalog["datasets"]]))
        sources = json.loads((self.out / "sources.json").read_text(encoding="utf-8"))["sources"]
        for source in sources:
            self.assertEqual(source["partitioned"]["dataset"], source["id"])
            self.assertEqual(source["file"], "")
            self.assertEqual(source["row_group_stats"], [])
            self.assertEqual(source["ir_source"]["uri"], f"gf://dataset/{source['id']}")

    def test_province_overview_keeps_land_provinces_only(self):
        path = self.root / "admin.parquet"
        connection = duckdb.connect()
        try:
            connection.execute("LOAD spatial")
            connection.execute(
                "COPY (SELECT * FROM (VALUES "
                "('b', 'B', 'region', true, ST_GeomFromText('POLYGON((105 10,106 10,106 11,105.5 11.000001,105 11,105 10))')), "
                "('a', 'A', 'region', true, ST_GeomFromText('POLYGON((107 12,108.123456 12,108 13,107 12))')), "
                "('sea', 'Sea', 'region', false, ST_GeomFromText('POLYGON((109 12,110 12,110 13,109 12))')), "
                "('town', 'Town', 'locality', true, ST_GeomFromText('POLYGON((105 10,105.1 10,105.1 10.1,105 10))'))"
                f") t(id, name, subtype, is_land, geometry)) TO '{path.as_posix()}' (FORMAT parquet)"
            )
        finally:
            connection.close()
        overview = pilot.province_overview([path])
        self.assertEqual([f["properties"]["id"] for f in overview["features"]], ["a", "b"])
        self.assertEqual(len(overview["features"][1]["geometry"]["coordinates"][0]), 5, "the near-collinear vertex is simplified away")
        self.assertIn([108.1235, 12.0], [list(point) for point in overview["features"][0]["geometry"]["coordinates"][0]])

    def test_province_overview_is_absent_without_province_columns(self):
        files = sorted(self.build.glob("*/*.parquet"))
        self.assertIsNone(pilot.province_overview(files))

    def test_catalog_requests_the_reviewed_vietnam_start_view(self):
        self.run_pack()
        catalog = json.loads((self.out / "catalog.json").read_text(encoding="utf-8"))
        self.assertEqual(catalog["start_view"], {"kind": "vietnam"})

    def test_bundled_manifests_travel_with_the_pack(self):
        commit = "a" * 40
        pack = self.run_pack(mode="published", base_url=f"https://cdn.example.test/repository@{commit}/", commit=commit, bundle_manifests=True)
        for dataset, registration in pack["datasets"].items():
            self.assertEqual(registration["manifest_url"], f"demo/partitions/{dataset}.json")
            bundled = self.out / "partitions" / f"{dataset}.json"
            self.assertEqual(hashlib.sha256(bundled.read_bytes()).hexdigest(), registration["sha256"])
            urls = [p["url"] for p in json.loads(bundled.read_text(encoding="utf-8"))["partitions"]]
            self.assertTrue(all(commit in url for url in urls))

    def test_mode_validation(self):
        for url in ("https://example.test/pilot/", "http://127.0.0.1/pilot/"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.run_pack(base_url=url)
        with self.assertRaises(ValueError):
            self.run_pack(mode="published", base_url="https://example.test/latest/", commit="a" * 40)
        with self.assertRaises(ValueError):
            self.run_pack(mode="published", base_url="https://example.test/data/", commit="not-hex")
        commit = "a" * 40
        pack = self.run_pack(
            mode="published",
            base_url=f"https://cdn.example.test/repository@{commit}/",
            commit=commit,
        )
        self.assertEqual(pack["host"]["commit"], commit)
        self.assertTrue(all(commit in item["manifest_url"] for item in pack["datasets"].values()))

    def test_stage_is_immutable_unless_overwrite(self):
        self.run_pack()
        self.run_pack()
        target = self.stage / "v-test-2/overture_buildings/q030.parquet.zip"
        target.write_bytes(b"changed")
        with self.assertRaises(FileExistsError):
            self.run_pack()
        self.run_pack(overwrite=True)
        self.assertEqual(target.read_bytes(), (self.build / "overture_buildings/q030.parquet").read_bytes())

    def test_outputs_are_deterministic(self):
        self.run_pack()
        first = {path.name: path.read_bytes() for path in self.out.iterdir() if path.is_file()}
        second_stage = self.root / "stage-second"
        second_out = self.root / "out-second"
        self.run_pack(stage=second_stage, out=second_out)
        second = {path.name: path.read_bytes() for path in second_out.iterdir() if path.is_file()}
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
