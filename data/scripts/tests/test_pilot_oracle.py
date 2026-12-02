"""Offline synthetic tests for the unpartitioned pilot oracle."""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

import duckdb

sys.path.insert(0, str(Path(__file__).parents[1]))

import build_partitions as builder
import pilot_oracle as oracle
import quadtree_partition as quadtree


REGIONS = ("hanoi", "da_nang", "buon_ma_thuot", "mekong_can_tho", "hcmc")

class PilotOracleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.gettempdir()) / f"geofabric-wp8c-{uuid.uuid4().hex}"
        cls.raw = cls.root / "raw"
        cls.build = cls.root / "build"
        cls.raw.mkdir(parents=True)
        (cls.raw / "buildings").mkdir()
        connection = duckdb.connect()
        try:
            try:
                connection.execute("LOAD spatial")
            except Exception as error:
                raise unittest.SkipTest(
                    f"DuckDB spatial extension is unavailable offline: {error}"
                )
            connection.execute(
                """
                CREATE TABLE features(
                  id VARCHAR, label VARCHAR, geometry GEOMETRY,
                  bbox STRUCT(xmin DOUBLE, ymin DOUBLE, xmax DOUBLE, ymax DOUBLE)
                )
                """
            )
            paths = []
            for region_index, region in enumerate(REGIONS):
                connection.execute("DELETE FROM features")
                connection.execute(
                    """
                    INSERT INTO features
                    SELECT ? || '-' || i::VARCHAR, 'ordinary', ST_Point(x, y),
                           {'xmin': x - 0.00015, 'ymin': y - 0.00015,
                            'xmax': x + 0.00015, 'ymax': y + 0.00015}
                    FROM (
                      SELECT i,
                        CASE WHEN i % 2 = 0 THEN 111.99 ELSE 112.01 END
                          + ((i % 17) - 8) * 0.00003 AS x,
                        CASE WHEN (i / 2)::INTEGER % 2 = 0 THEN 15.99 ELSE 16.01 END
                          + ((i % 13) - 6) * 0.00003 AS y
                      FROM range(600) r(i)
                    )
                    """,
                    [region],
                )
                # Its centre belongs to q0, while its covering bbox crosses both
                # root cell borders. Nearby q1/q2/q3 data make two-shard overlap real.
                connection.execute(
                    """
                    INSERT INTO features VALUES
                    (?, 'crossing', ST_Point(111.9999, 15.9999),
                     {'xmin': 111.989, 'ymin': 15.989,
                      'xmax': 112.011, 'ymax': 16.011})
                    """,
                    [f"{region}-cross"],
                )
                path = cls.raw / "buildings" / f"{region}.parquet"
                connection.execute(
                    "COPY (SELECT * FROM features ORDER BY id) TO ? (FORMAT parquet)",
                    [str(path)],
                )
                paths.append(path)
        finally:
            connection.close()

        config = builder.DatasetConfig(
            dataset_id="overture_buildings",
            theme="buildings",
            source_release="synthetic-release",
            license="test-only",
            target_bytes=18_000,
            hard_cap_bytes=2_000_000,
            row_group_size=1000,
        )
        cls.manifest = builder.build_partitions(
            paths, cls.build, config, "synthetic-v2"
        )
        cls.partitions = cls.manifest["partitions"]
        cls.regions_path = cls.root / "regions-source.json"
        cls.regions_path.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "overture_release": "synthetic-release",
                    "regions": {
                        region: [111.97, 15.97, 112.03, 16.03]
                        for region in REGIONS
                    },
                }
            ),
            encoding="utf-8",
        )

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "root") and cls.root.exists():
            shutil.rmtree(cls.root)

    def test_closed_overlap_and_hash_equal_brute_force(self):
        self.assertTrue(oracle.bbox_overlaps([0, 0, 1, 1], [1, 1, 2, 2]))
        connection = duckdb.connect()
        try:
            paths = [
                self.raw / "buildings" / f"{region}.parquet"
                for region in REGIONS
            ]
            relation = oracle._raw_relation(paths, dedupe=False)
            window = [111.9898, 15.9898, 111.9902, 15.9902]
            count, digest, ids = oracle.expected_for_window(
                connection, relation, window
            )
            raw_rows = connection.execute(
                f'SELECT id, bbox FROM {relation} ORDER BY id'
            ).fetchall()
            brute = [
                row[0]
                for row in raw_rows
                if oracle.bbox_overlaps(
                    [row[1]["xmin"], row[1]["ymin"], row[1]["xmax"], row[1]["ymax"]],
                    window,
                )
            ]
            self.assertEqual(count, len(brute))
            self.assertEqual(ids, brute)
            self.assertEqual(
                digest,
                hashlib.sha256("\n".join(brute).encode("utf-8")).hexdigest(),
            )
        finally:
            connection.close()

    def test_identical_duplicates_are_counted_once(self):
        duplicate = self.root / "duplicate.parquet"
        source = self.raw / "buildings" / "hanoi.parquet"
        connection = duckdb.connect()
        try:
            connection.execute(
                f"COPY (SELECT * FROM read_parquet({oracle._quote(source)}) LIMIT 1) "
                f"TO {oracle._quote(duplicate)} (FORMAT parquet)"
            )
            relation = oracle._raw_relation([source, duplicate], dedupe=True)
            count, _, ids = oracle.expected_for_window(
                connection, relation, [111.0, 15.0, 113.0, 17.0]
            )
            self.assertEqual(count, 601)
            self.assertEqual(len(ids), len(set(ids)))
        finally:
            connection.close()

    def _generate(self, out: Path, **kwargs):
        with mock.patch.dict(
            oracle.DATASETS, {"overture_buildings": "buildings"}, clear=True
        ):
            return oracle.generate_oracle(
                self.raw,
                self.build,
                out,
                per_kind=kwargs.pop("per_kind", 1),
                seed=20261103,
                regions_path=self.regions_path,
                **kwargs,
            )

    def test_genuine_manifest_windows_and_determinism(self):
        first = self.root / "oracle-first"
        second = self.root / "oracle-second"
        document, regions = self._generate(first)
        self._generate(second)
        self.assertEqual(
            (first / "oracle.json").read_bytes(),
            (second / "oracle.json").read_bytes(),
        )
        self.assertEqual(
            (first / "regions.json").read_bytes(),
            (second / "regions.json").read_bytes(),
        )
        by_kind = {kind: [] for kind in ("single", "multi", "straddle")}
        for item in document["windows"]:
            by_kind[item["kind"]].append(item)
            self.assertGreater(item["expected"]["count"], 0)
            shard_count = len(item["expected"]["shards"])
            if item["kind"] == "single":
                self.assertEqual(shard_count, 1)
            else:
                self.assertIn(shard_count, range(2, 5))
        for kind, items in by_kind.items():
            self.assertTrue(items, f"synthetic data produced no {kind} window")

        straddle = by_kind["straddle"][0]
        crossing = [111.989, 15.989, 112.011, 16.011]
        self.assertTrue(oracle.bbox_overlaps(straddle["bbox"], crossing))
        cx = cy = 0.0
        cx, cy = 111.9999, 15.9999
        owner = quadtree.leaf_for_point(
            [part["id"] for part in self.partitions], cx, cy
        )
        self.assertIn(owner, straddle["expected"]["shards"])
        self.assertTrue(oracle._crosses_owner_border(crossing, owner))

        for region in REGIONS:
            entry = regions["regions"][region]
            self.assertEqual(entry["center"], [112.0, 16.0])
            self.assertEqual(
                entry["building_shards"],
                oracle.intersecting_shards(self.partitions, entry["bbox"]),
            )

    def test_zero_feature_windows_are_not_emitted_and_skip_is_recorded(self):
        out = self.root / "oracle-skipped"
        document, _ = self._generate(
            out, max_counts={"overture_buildings": 0}
        )
        self.assertEqual(document["windows"], [])
        self.assertEqual(len(document["skipped"]), len(REGIONS) * 3)
        self.assertTrue(all(item["reason"] for item in document["skipped"]))


if __name__ == "__main__":
    unittest.main()
