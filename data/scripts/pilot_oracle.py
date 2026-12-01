"""Build deterministic viewport expectations from the unpartitioned pilot data."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import random
from typing import Any, Iterable, Mapping, Sequence

import duckdb

import quadtree_partition as quadtree


DATASETS = {
    "overture_buildings": "buildings",
    "overture_transport": "roads",
    "overture_places": "places",
    "overture_landuse": "landuse",
}
DEFAULT_MAX_COUNTS = {
    "overture_buildings": 20_000,
    "overture_transport": 5_000,
    "overture_places": 5_000,
    "overture_landuse": 5_000,
}


def bbox_overlaps(left: Sequence[float], right: Sequence[float]) -> bool:
    """Return closed-interval overlap, matching geo-lowering's BboxFilter."""

    return (
        left[0] <= right[2]
        and left[2] >= right[0]
        and left[1] <= right[3]
        and left[3] >= right[1]
    )


def _quote(value: str | Path) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _raw_relation(paths: Sequence[Path], *, dedupe: bool) -> str:
    if not paths:
        raise ValueError("raw source list is empty")
    items = ", ".join(_quote(path) for path in paths)
    read = f"read_parquet([{items}], union_by_name=true)"
    return f"(SELECT DISTINCT * FROM {read})" if dedupe else read


def _overlap_sql() -> str:
    # Keep this visibly identical to crates/geo-lowering/src/lib.rs.
    return (
        '"bbox".xmin <= ? AND "bbox".xmax >= ? AND '
        '"bbox".ymin <= ? AND "bbox".ymax >= ?'
    )


def expected_for_window(
    connection: duckdb.DuckDBPyConnection,
    relation: str,
    window: Sequence[float],
) -> tuple[int, str, list[str]]:
    """Return count, stable id hash, and sorted ids for one raw-data window."""

    west, south, east, north = map(float, window)
    rows = connection.execute(
        f'SELECT "id" FROM {relation} WHERE {_overlap_sql()} ORDER BY "id"',
        [east, west, north, south],
    ).fetchall()
    ids = [str(row[0]) for row in rows]
    digest = hashlib.sha256("\n".join(ids).encode("utf-8")).hexdigest()
    return len(ids), digest, ids


def intersecting_shards(
    partitions: Sequence[Mapping[str, Any]], window: Sequence[float]
) -> list[str]:
    return sorted(
        str(partition["id"])
        for partition in partitions
        if bbox_overlaps(partition["bbox"], window)
    )


def _window(cx: float, cy: float, half: float) -> list[float]:
    return [cx - half, cy - half, cx + half, cy + half]


def _halves(region_bbox: Sequence[float]) -> list[float]:
    base = max(region_bbox[2] - region_bbox[0], region_bbox[3] - region_bbox[1]) / 8
    return [base * (0.62**step) for step in range(28)]


def _sample_features(
    connection: duckdb.DuckDBPyConnection, relation: str, limit: int = 6000
) -> list[tuple[str, float, float, float, float]]:
    rows = connection.execute(
        f"""
        SELECT cast("id" AS VARCHAR), "bbox".xmin, "bbox".ymin,
               "bbox".xmax, "bbox".ymax
        FROM {relation}
        WHERE "bbox".xmin IS NOT NULL AND "bbox".ymin IS NOT NULL
          AND "bbox".xmax IS NOT NULL AND "bbox".ymax IS NOT NULL
        ORDER BY hash("id"), "id"
        LIMIT {int(limit)}
        """
    ).fetchall()
    return [(str(row[0]), *map(float, row[1:])) for row in rows]


def _owner(partitions: Sequence[Mapping[str, Any]], x: float, y: float) -> str | None:
    regular = [str(part["id"]) for part in partitions if str(part["id"]).startswith("q")]
    if not regular:
        return None
    try:
        return quadtree.leaf_for_point(regular, x, y)
    except LookupError:
        return None


def _crosses_owner_border(feature: Sequence[float], owner: str) -> bool:
    west, south, east, north = quadtree.cell_bbox(owner)
    return feature[0] < west or feature[1] < south or feature[2] > east or feature[3] > north


def _single_candidates(
    features: Sequence[tuple[str, float, float, float, float]],
    partitions: Sequence[Mapping[str, Any]],
) -> Iterable[tuple[float, float, float]]:
    for _, xmin, ymin, xmax, ymax in features:
        yield (xmin + xmax) / 2, (ymin + ymax) / 2, max(xmax - xmin, ymax - ymin) / 2
    for part in partitions:
        west, south, east, north = map(float, part["bbox"])
        yield (west + east) / 2, (south + north) / 2, 0.0


def _multi_candidates(
    partitions: Sequence[Mapping[str, Any]],
) -> Iterable[tuple[float, float]]:
    for index, first in enumerate(partitions):
        a = list(map(float, first["bbox"]))
        for second in partitions[index + 1 :]:
            b = list(map(float, second["bbox"]))
            west, south = max(a[0], b[0]), max(a[1], b[1])
            east, north = min(a[2], b[2]), min(a[3], b[3])
            if west <= east and south <= north:
                yield (west + east) / 2, (south + north) / 2


def _accept(
    connection: duckdb.DuckDBPyConnection,
    relation: str,
    partitions: Sequence[Mapping[str, Any]],
    window: Sequence[float],
    max_count: int,
    shard_range: range,
) -> dict[str, Any] | None:
    shards = intersecting_shards(partitions, window)
    if len(shards) not in shard_range:
        return None
    count, digest, _ = expected_for_window(connection, relation, window)
    if not 1 <= count <= max_count:
        return None
    return {"count": count, "ids_sha256": digest, "shards": shards}


def _derive_kind(
    kind: str,
    connection: duckdb.DuckDBPyConnection,
    relation: str,
    features: Sequence[tuple[str, float, float, float, float]],
    partitions: Sequence[Mapping[str, Any]],
    region_bbox: Sequence[float],
    max_count: int,
    wanted: int,
    rng: random.Random,
) -> list[tuple[list[float], dict[str, Any]]]:
    found: list[tuple[list[float], dict[str, Any]]] = []
    seen: set[tuple[float, ...]] = set()
    halves = _halves(region_bbox)

    if kind == "single":
        candidates = list(_single_candidates(features, partitions))
    elif kind == "multi":
        candidates = [(x, y, 0.0) for x, y in _multi_candidates(partitions)]
    else:
        candidates = []
        for _, xmin, ymin, xmax, ymax in features:
            cx, cy = (xmin + xmax) / 2, (ymin + ymax) / 2
            owner = _owner(partitions, cx, cy)
            feature_bbox = [xmin, ymin, xmax, ymax]
            if owner and _crosses_owner_border(feature_bbox, owner):
                minimum = max(cx - xmin, xmax - cx, cy - ymin, ymax - cy)
                candidates.append((cx, cy, minimum, owner))

    rng.shuffle(candidates)
    for candidate in candidates:
        cx, cy, minimum = candidate[:3]
        if not bbox_overlaps([cx, cy, cx, cy], region_bbox):
            continue
        choices = halves
        if kind == "straddle":
            choices = [max(minimum * 1.000001, halves[-1])] + [
                max(minimum * 1.000001, half) for half in halves
            ]
        for half in choices:
            if half < minimum:
                continue
            window = _window(cx, cy, half)
            key = tuple(round(value, 12) for value in window)
            if key in seen:
                continue
            seen.add(key)
            expected = _accept(
                connection,
                relation,
                partitions,
                window,
                max_count,
                range(1, 2) if kind == "single" else range(2, 5),
            )
            if expected is None:
                continue
            if kind == "straddle" and candidate[3] not in expected["shards"]:
                continue
            found.append((window, expected))
            break
        if len(found) >= wanted:
            break
    return found


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def generate_oracle(
    raw: Path,
    build: Path,
    out: Path,
    *,
    per_kind: int = 2,
    seed: int = 20261103,
    regions_path: Path | None = None,
    max_counts: Mapping[str, int] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Generate and write ``oracle.json`` and ``regions.json``."""

    if per_kind < 1:
        raise ValueError("per_kind must be positive")
    regions_path = regions_path or raw.parent / "regions.json"
    region_document = _read_json(regions_path)
    region_boxes = region_document["regions"]
    release = region_document["overture_release"]
    regions = tuple(region_boxes)  # the regions file decides which pilot this is
    limits = dict(DEFAULT_MAX_COUNTS if max_counts is None else max_counts)
    manifests = {
        dataset: _read_json(build / dataset / "partitions.json") for dataset in DATASETS
    }
    versions = {manifest["data_version"] for manifest in manifests.values()}
    if len(versions) != 1:
        raise ValueError("all build manifests must have the same data_version")
    data_version = versions.pop()

    windows: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    connection = duckdb.connect()
    try:
        for dataset, theme in DATASETS.items():
            all_paths = [raw / theme / f"{region}.parquet" for region in regions]
            relation = _raw_relation(all_paths, dedupe=dataset == "overture_transport")
            partitions = manifests[dataset]["partitions"]
            for region in regions:
                region_relation = _raw_relation(
                    [raw / theme / f"{region}.parquet"], dedupe=False
                )
                features = _sample_features(connection, region_relation)
                for kind in ("single", "multi", "straddle"):
                    rng = random.Random(f"{seed}:{dataset}:{region}:{kind}")
                    derived = _derive_kind(
                        kind,
                        connection,
                        relation,
                        features,
                        partitions,
                        region_boxes[region],
                        limits[dataset],
                        per_kind,
                        rng,
                    )
                    for number, (bbox, expected) in enumerate(derived, 1):
                        windows.append(
                            {
                                "id": f"{dataset}-{region}-{kind}-{number}",
                                "dataset": dataset,
                                "region": region,
                                "kind": kind,
                                "bbox": bbox,
                                "zoom": 15.5,
                                "expected": expected,
                            }
                        )
                    if len(derived) < per_kind:
                        skipped.append(
                            {
                                "dataset": dataset,
                                "region": region,
                                "kind": kind,
                                "reason": f"found {len(derived)} of {per_kind} valid windows",
                            }
                        )
    finally:
        connection.close()

    oracle = {
        "schema": 1,
        "release": release,
        "data_version": data_version,
        "windows": windows,
        "skipped": skipped,
    }
    building_parts = manifests["overture_buildings"]["partitions"]
    region_output = {
        "schema": 1,
        "release": release,
        "data_version": data_version,
        "regions": {
            region: {
                "bbox": list(map(float, region_boxes[region])),
                "center": [
                    (region_boxes[region][0] + region_boxes[region][2]) / 2,
                    (region_boxes[region][1] + region_boxes[region][3]) / 2,
                ],
                "zoom": 11,
                "building_shards": intersecting_shards(
                    building_parts, region_boxes[region]
                ),
            }
            for region in regions
        },
    }
    _write_json(out / "oracle.json", oracle)
    _write_json(out / "regions.json", region_output)
    return oracle, region_output


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", type=Path, default=Path("data/pilot/raw"))
    parser.add_argument("--build", type=Path, default=Path("data/pilot/build/v2"))
    parser.add_argument("--out", type=Path, default=Path("web/e2e-pilot"))
    parser.add_argument("--per-kind", type=int, default=2)
    parser.add_argument("--seed", type=int, default=20261103)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    oracle, _ = generate_oracle(
        args.raw, args.build, args.out, per_kind=args.per_kind, seed=args.seed
    )
    print("dataset\tregion\tkind\tcount\tshards")
    for item in oracle["windows"]:
        expected = item["expected"]
        print(
            f"{item['dataset']}\t{item['region']}\t{item['kind']}\t"
            f"{expected['count']}\t{','.join(expected['shards'])}"
        )
    print("skipped:")
    for item in oracle["skipped"]:
        print(
            f"- {item['dataset']} / {item['region']} / {item['kind']}: "
            f"{item['reason']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
