"""Cut a smaller pilot out of already fetched pilot files (no network).

Region layers are copied for the regions of the new regions file. The national admin file keeps every country and province feature and
only the finer divisions (localities and below) that touch one of those regions.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil

import duckdb

THEMES = ("buildings", "roads", "places", "landuse")
NATIONAL_SUBTYPES = ("country", "region")


def _quote(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def subset(source: Path, out: Path, regions: dict[str, list[float]]) -> dict[str, int]:
    """Write ``out/<theme>/<region>.parquet`` and ``out/admin/vn.parquet``; return the admin row counts."""

    for theme in THEMES:
        (out / theme).mkdir(parents=True, exist_ok=True)
        for region in regions:
            shutil.copyfile(source / theme / f"{region}.parquet", out / theme / f"{region}.parquet")
    windows = " OR ".join(
        f'("bbox".xmin <= {float(e)} AND "bbox".xmax >= {float(w)} AND "bbox".ymin <= {float(n)} AND "bbox".ymax >= {float(s)})'
        for w, s, e, n in regions.values()
    )
    national = ", ".join(_quote(value) for value in NATIONAL_SUBTYPES)
    admin = source / "admin" / "vn.parquet"
    target = out / "admin" / "vn.parquet"
    target.parent.mkdir(parents=True, exist_ok=True)
    connection = duckdb.connect()
    try:
        connection.execute("INSTALL spatial")
        connection.execute("LOAD spatial")
        connection.execute("SET preserve_insertion_order = true")
        connection.execute(
            f"COPY (SELECT * FROM read_parquet({_quote(admin)}) WHERE subtype IN ({national}) OR {windows}) "
            f"TO {_quote(target)} (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 1000)"
        )
        before = connection.execute(f"SELECT count(*) FROM read_parquet({_quote(admin)})").fetchone()[0]
        after = connection.execute(f"SELECT count(*) FROM read_parquet({_quote(target)})").fetchone()[0]
    finally:
        connection.close()
    return {"admin_rows_before": before, "admin_rows_after": after}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("data/pilot/raw"))
    parser.add_argument("--out", type=Path, default=Path("data/pilot/public/raw"))
    parser.add_argument("--regions", type=Path, default=Path("data/pilot/public/regions.json"))
    args = parser.parse_args(argv)
    regions = json.loads(args.regions.read_text(encoding="utf-8"))["regions"]
    print(json.dumps(subset(args.source, args.out, regions)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
