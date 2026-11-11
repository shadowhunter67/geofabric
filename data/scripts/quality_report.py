"""Create deterministic quality reports for built GeoFabric shard datasets."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from pathlib import Path
from typing import Any, Sequence

import duckdb


SANITY_BOX = (100.0, 6.0, 118.0, 25.0)
SHARD_WARNING_BYTES = 50_000_000


class InputError(RuntimeError):
    """An input is absent or cannot be used to produce a report."""


def _identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _sql_string(value: str | Path) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _json_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _load_manifest(dataset_dir: Path) -> dict[str, Any]:
    path = dataset_dir / "partitions.json"
    if not path.is_file():
        raise InputError(f"missing input file: {path}")
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise InputError(f"cannot read {path}: {error}") from error
    if manifest.get("schema") != 3:
        raise InputError(f"unsupported manifest schema in {path}: {manifest.get('schema')!r}")
    if not isinstance(manifest.get("partitions"), list) or not manifest["partitions"]:
        raise InputError(f"manifest has no partitions: {path}")
    return manifest


def _paths_and_integrity(
    dataset_dir: Path, manifest: dict[str, Any]
) -> tuple[list[Path], dict[str, Any]]:
    paths: list[Path] = []
    sha_failures: list[str] = []
    byte_failures: list[str] = []
    for partition in manifest["partitions"]:
        shard_id = partition.get("id")
        if not isinstance(shard_id, str) or not shard_id:
            raise InputError("manifest partition has no valid id")
        path = dataset_dir / f"{shard_id}.parquet"
        if not path.is_file():
            raise InputError(f"missing input file: {path}")
        paths.append(path)
        if path.stat().st_size != partition.get("bytes"):
            byte_failures.append(shard_id)
        if _sha256(path) != partition.get("sha256"):
            sha_failures.append(shard_id)
    return paths, {
        "bytes_ok": not byte_failures,
        "bytes_failed_shards": byte_failures,
        "sha256_ok": not sha_failures,
        "sha256_failed_shards": sha_failures,
    }


def _relation(paths: Sequence[Path]) -> str:
    values = ", ".join(_sql_string(path.resolve()) for path in paths)
    return f"read_parquet([{values}], union_by_name=true)"


def _load_spatial(connection: duckdb.DuckDBPyConnection) -> None:
    try:
        connection.execute("LOAD spatial")
    except Exception as error:
        raise InputError(f"DuckDB spatial extension is unavailable: {error}") from error


def build_report(dataset_dir: str | Path) -> dict[str, Any]:
    """Measure every shard in one dataset and return a JSON-serializable report."""

    dataset_dir = Path(dataset_dir)
    manifest = _load_manifest(dataset_dir)
    paths, integrity = _paths_and_integrity(dataset_dir, manifest)
    relation = _relation(paths)
    connection = duckdb.connect()
    try:
        _load_spatial(connection)
        description = connection.execute(f"DESCRIBE SELECT * FROM {relation}").fetchall()
        columns = [(row[0], str(row[1]).upper()) for row in description]
        types = dict(columns)
        for required in ("id", "geometry", "bbox"):
            if required not in types:
                raise InputError(f"shards have no required {required!r} column")

        geometry = _identifier("geometry")
        geometry_sql = (
            f"ST_GeomFromWKB({geometry})" if types["geometry"] == "BLOB" else geometry
        )
        rows, distinct_ids, null_ids, null_geometry = connection.execute(
            f"SELECT count(*), count(DISTINCT id), count(*) FILTER (WHERE id IS NULL), "
            f"count(*) FILTER (WHERE geometry IS NULL) FROM {relation}"
        ).fetchone()
        duplicate_samples = [
            row[0]
            for row in connection.execute(
                f"SELECT id FROM {relation} GROUP BY id HAVING count(*) > 1 "
                "ORDER BY id NULLS LAST LIMIT 5"
            ).fetchall()
        ]

        bbox_members = ("xmin", "ymin", "xmax", "ymax")
        bbox_counts: dict[str, int] = {}
        for member in bbox_members:
            expression = f"bbox.{member}"
            bbox_counts[member] = connection.execute(
                f"SELECT count(*) FILTER (WHERE {expression} IS NULL OR NOT isfinite({expression})) "
                f"FROM {relation}"
            ).fetchone()[0]

        other_nulls = []
        for name, _ in sorted(columns, key=lambda item: item[0]):
            if name in {"id", "geometry", "bbox"}:
                continue
            count = connection.execute(
                f"SELECT count(*) FILTER (WHERE {_identifier(name)} IS NULL) FROM {relation}"
            ).fetchone()[0]
            other_nulls.append(
                {"column": name, "count": count, "share": count / rows if rows else 0.0}
            )

        invalid, empty = connection.execute(
            f"SELECT count(*) FILTER (WHERE geometry IS NOT NULL AND NOT ST_IsValid({geometry_sql})), "
            f"count(*) FILTER (WHERE geometry IS NOT NULL AND ST_IsEmpty({geometry_sql})) "
            f"FROM {relation}"
        ).fetchone()
        # Some offline DuckDB/spatial version pairs expose ST_GeometryType with
        # an unavailable GEOMETRY_TYPE enum.  The leading WKT token has the
        # same stable names and works for both native geometry and WKB input.
        geometry_type_sql = (
            f"upper(regexp_extract(ST_AsText({geometry_sql}), '^([A-Za-z]+)', 1))"
        )
        geometry_types = [
            {"type": row[0], "count": row[1]}
            for row in connection.execute(
                f"SELECT {geometry_type_sql}, count(*) FROM {relation} "
                "WHERE geometry IS NOT NULL GROUP BY 1 ORDER BY 1"
            ).fetchall()
        ]

        finite_bbox = " AND ".join(
            f"bbox.{member} IS NOT NULL AND isfinite(bbox.{member})" for member in bbox_members
        )
        extent_row = connection.execute(
            f"SELECT min(bbox.xmin), min(bbox.ymin), max(bbox.xmax), max(bbox.ymax) "
            f"FROM {relation} WHERE {finite_bbox}"
        ).fetchone()
        dataset_extent = [_json_value(value) for value in extent_row]
        extent_expr = "greatest(bbox.xmax - bbox.xmin, bbox.ymax - bbox.ymin)"
        feature_extent = connection.execute(
            f"SELECT quantile_cont({extent_expr}, 0.50), quantile_cont({extent_expr}, 0.95), "
            f"quantile_cont({extent_expr}, 0.99), max({extent_expr}) "
            f"FROM {relation} WHERE {finite_bbox}"
        ).fetchone()
        largest = connection.execute(
            f"SELECT id, bbox.xmin, bbox.ymin, bbox.xmax, bbox.ymax, {extent_expr} AS extent "
            f"FROM {relation} WHERE {finite_bbox} "
            "ORDER BY extent DESC, id NULLS LAST, bbox.xmin, bbox.ymin, bbox.xmax, bbox.ymax LIMIT 1"
        ).fetchone()
        largest_feature = None if largest is None else {
            "id": largest[0],
            "bbox": [float(value) for value in largest[1:5]],
            "extent_deg": float(largest[5]),
        }
        west, south, east, north = SANITY_BOX
        outside, over_five = connection.execute(
            f"SELECT count(*) FILTER (WHERE bbox.xmin < {west} OR bbox.ymin < {south} "
            f"OR bbox.xmax > {east} OR bbox.ymax > {north}), "
            "count(*) FILTER (WHERE bbox.xmax - bbox.xmin > 5 OR bbox.ymax - bbox.ymin > 5) "
            f"FROM {relation} WHERE {finite_bbox}"
        ).fetchone()

        sizes = sorted(int(partition["bytes"]) for partition in manifest["partitions"])
        size_distribution = {
            "max": sizes[-1],
            "median": (sizes[(len(sizes) - 1) // 2] + sizes[len(sizes) // 2]) / 2,
            "min": sizes[0],
            "p90": sizes[max(0, math.ceil(len(sizes) * 0.9) - 1)],
        }
        if size_distribution["median"].is_integer():
            size_distribution["median"] = int(size_distribution["median"])

        reasons = []
        duplicate_ids = rows - distinct_ids
        if duplicate_ids > 0:
            reasons.append("duplicate ids")
        if null_ids > 0:
            reasons.append("null ids")
        if null_geometry > 0:
            reasons.append("null geometries")
        if invalid > 0:
            reasons.append("invalid geometries")
        if outside > 0:
            reasons.append("features outside Vietnam sanity box")
        if sizes[-1] > SHARD_WARNING_BYTES:
            reasons.append("shard above 50000000 bytes")
        extent_outside = (
            all(value is not None for value in dataset_extent)
            and (
                dataset_extent[0] < west
                or dataset_extent[1] < south
                or dataset_extent[2] > east
                or dataset_extent[3] > north
            )
        )
        if extent_outside:
            reasons.append("dataset extent outside Vietnam sanity box")

        return {
            "data_version": manifest.get("data_version"),
            "dataset": manifest.get("dataset"),
            "dataset_extent": dataset_extent,
            "distinct_ids": distinct_ids,
            "duplicate_id_samples": duplicate_samples,
            "duplicate_ids": duplicate_ids,
            "empty_geometries": empty,
            "feature_extent_deg": {
                "max": _json_value(feature_extent[3]),
                "p50": _json_value(feature_extent[0]),
                "p95": _json_value(feature_extent[1]),
                "p99": _json_value(feature_extent[2]),
            },
            "features_outside_vietnam_sanity_box": outside,
            "features_over_5_degrees": over_five,
            "geometry_types": geometry_types,
            "integrity": integrity,
            "invalid_geometries": invalid,
            "largest_feature": largest_feature,
            "nulls": {
                "bbox_members": {
                    "by_member": bbox_counts,
                    "total": sum(bbox_counts.values()),
                },
                "geometry": null_geometry,
                "id": null_ids,
                "other_columns": other_nulls,
            },
            "partition_scheme": manifest.get("partition_scheme"),
            "partitions": len(sizes),
            "rows": rows,
            "shard_size_bytes": size_distribution,
            "total_bytes": sum(sizes),
            "reasons": reasons,
            "verdict": "attention" if reasons else "ok",
        }
    except duckdb.Error as error:
        raise InputError(f"cannot analyze shards in {dataset_dir}: {error}") from error
    finally:
        connection.close()


def write_report(report: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _print_row(report: dict[str, Any]) -> None:
    extents = report["feature_extent_deg"]
    print(
        f"{report['dataset']}\t{report['rows']}\t{report['duplicate_ids']}\t"
        f"{report['invalid_geometries']}\t{report['features_outside_vietnam_sanity_box']}\t"
        f"{extents['p99']}\t{extents['max']}\t{report['verdict']}"
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--dataset-dir", type=Path)
    inputs.add_argument("--all-under", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--out-dir", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.dataset_dir is not None and args.out_dir is not None:
        _parser().error("--out-dir requires --all-under")
    if args.all_under is not None and args.out is not None:
        _parser().error("--out requires --dataset-dir")
    if args.all_under is not None and args.out_dir is None:
        _parser().error("--all-under requires --out-dir")

    dataset_dirs = [args.dataset_dir] if args.dataset_dir is not None else sorted(
        path for path in args.all_under.iterdir()
        if path.is_dir() and (path / "partitions.json").is_file()
    )
    exit_code = 0
    for dataset_dir in dataset_dirs:
        try:
            report = build_report(dataset_dir)
            output = args.out if args.dataset_dir is not None else args.out_dir / f"{dataset_dir.name}.json"
            if output is not None:
                write_report(report, output)
            _print_row(report)
            if not report["integrity"]["sha256_ok"] or not report["integrity"]["bytes_ok"]:
                exit_code = 1
        except (InputError, OSError) as error:
            print(f"quality_report: {error}", file=sys.stderr)
            exit_code = 1
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
