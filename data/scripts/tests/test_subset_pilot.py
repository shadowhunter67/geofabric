from __future__ import annotations

import shutil
import sys
import unittest
import uuid
from pathlib import Path

import duckdb


ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "data/scripts"))
import subset_pilot


class SubsetPilotTests(unittest.TestCase):
    def setUp(self):
        self.root = ROOT / f".subset-test-{uuid.uuid4().hex}"
        self.source = self.root / "source"
        for theme in (*subset_pilot.THEMES, "admin"):
            (self.source / theme).mkdir(parents=True)
        for theme in subset_pilot.THEMES:
            (self.source / theme / "inside.parquet").write_bytes(theme.encode())
            (self.source / theme / "dropped.parquet").write_bytes(b"x")
        connection = duckdb.connect()
        try:
            target = (self.source / "admin" / "vn.parquet").as_posix()
            connection.execute(
                "COPY (SELECT id, subtype, struct_pack(xmin := x, ymin := y, xmax := x + 0.1, ymax := y + 0.1) AS bbox FROM (VALUES "
                "('far-province', 'region', 100.0, 20.0), ('country', 'country', 100.0, 20.0), "
                "('near-town', 'locality', 105.5, 10.5), ('far-town', 'locality', 100.0, 20.0)) t(id, subtype, x, y)) "
                f"TO '{target}' (FORMAT parquet)"
            )
        finally:
            connection.close()

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_keeps_provinces_and_only_the_finer_divisions_of_the_regions(self):
        out = self.root / "out"
        report = subset_pilot.subset(self.source, out, {"inside": [105.0, 10.0, 106.0, 11.0]})
        self.assertEqual(report, {"admin_rows_before": 4, "admin_rows_after": 3})
        connection = duckdb.connect()
        try:
            rows = connection.execute(f"SELECT id FROM read_parquet('{(out / 'admin' / 'vn.parquet').as_posix()}') ORDER BY id").fetchall()
        finally:
            connection.close()
        self.assertEqual([row[0] for row in rows], ["country", "far-province", "near-town"])
        for theme in subset_pilot.THEMES:
            self.assertEqual([p.name for p in (out / theme).iterdir()], ["inside.parquet"])


if __name__ == "__main__":
    unittest.main()
