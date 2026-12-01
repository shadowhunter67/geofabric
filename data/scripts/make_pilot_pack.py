"""Stage immutable pilot shards and build the partitioned static-demo pack."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from pathlib import Path
from urllib.parse import unquote, urlparse

import pyarrow.parquet as pq

from make_public_demo import GEOMETRY_NAMES, column_type


ROOT = Path(__file__).resolve().parents[2]
MAX_SHARD_BYTES = 20_000_000  # jsDelivr's default single-file limit for GitHub (ADR-017)
OVERVIEW_TOLERANCE_DEG = 0.004  # about 400 m: under a pixel below zoom 8
CELL_ID = re.compile(r"^[qL][0-3]{0,13}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
COMMIT = re.compile(r"^[0-9a-fA-F]{40}$")
OLD_MANIFESTS = {
    "overture_buildings": "overture_buildings_vn_south",
    "overture_transport": "overture_transport_hcm",
    "overture_places": "overture_places_hcm",
    "overture_admin": "overture_admin_hcm",
    "overture_landuse": "overture_landuse_hcm",
}
COVERAGE_NAME = "Pilot regions: Hanoi, Da Nang, Buon Ma Thuot, Can Tho (Mekong Delta), Ho Chi Minh City"
LICENSE = "ODbL-1.0 (derived database; attribution required, see docs/DATA-LICENSES.md)"
NOTE = (
    "Plain GeoParquet shards. The files carry a .zip suffix so that CDNs and "
    "static hosts do not transfer-compress them: a compressed representation "
    "breaks HTTP byte ranges."
)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path: Path, value: object, *, compact: bool = False, sort_keys: bool = True) -> bytes:
    text = (
        json.dumps(value, ensure_ascii=False, sort_keys=sort_keys, separators=(",", ":"))
        if compact
        else json.dumps(value, ensure_ascii=False, sort_keys=sort_keys, indent=2)
    ) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return text.encode("utf-8")


def immutable_write(path: Path, content: bytes, overwrite: bool) -> None:
    if path.exists():
        if path.read_bytes() == content:
            return
        if not overwrite:
            raise FileExistsError(f"published stage asset is immutable and differs: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def validate_base_url(mode: str, base_url: str, commit: str | None) -> str:
    if any(token in base_url.lower() for token in ("latest", "@main", "@master")):
        raise ValueError("base URL must be immutable; latest, @main and @master are forbidden")
    parsed = urlparse(base_url)
    if parsed.query or parsed.fragment or not base_url.endswith("/"):
        raise ValueError("base URL must end in '/' and have no query or fragment")
    if mode == "local":
        if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost") or parsed.port is None:
            raise ValueError("local mode requires a loopback http base URL with an explicit port")
    else:
        if not commit or not COMMIT.fullmatch(commit):
            raise ValueError("published mode requires a 40 hexadecimal character --commit")
        if parsed.scheme != "https":
            raise ValueError("published mode requires an https base URL")
        if commit.lower() not in unquote(base_url).lower():
            raise ValueError("published base URL must contain the pinned commit")
    return base_url


def is_box(value: object) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 4
        and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in value)
        and value[0] < value[2]
        and value[1] < value[3]
    )


def union_boxes(boxes: list[list[float]]) -> list[float]:
    return [min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)]


def cell_bbox(cell_id: str) -> list[float]:
    west, south, east, north = 96.0, 0.0, 128.0, 32.0
    for digit in cell_id[1:]:
        middle_x = (west + east) / 2
        middle_y = (south + north) / 2
        if digit in ("0", "2"):
            east = middle_x
        else:
            west = middle_x
        if digit in ("0", "1"):
            north = middle_y
        else:
            south = middle_y
    return [west, south, east, north]


def boxes_intersect(a: list[float], b: list[float]) -> bool:
    return a[0] <= b[2] and a[2] >= b[0] and a[1] <= b[3] and a[3] >= b[1]


def validate_manifest(manifest: dict, stage: str) -> None:
    errors: list[str] = []
    if manifest.get("schema") != 3:
        errors.append("schema must be 3")
    version = manifest.get("data_version")
    if not isinstance(version, str) or not version or any(token in version.lower() for token in ("latest", "@main", "@master")):
        errors.append("data_version must be immutable; latest, @main and @master are forbidden")
    if not manifest.get("dataset"):
        errors.append("dataset id is empty")
    if not manifest.get("partition_scheme"):
        errors.append("partition_scheme is empty")
    min_zoom = manifest.get("min_zoom")
    if not isinstance(min_zoom, (int, float)) or isinstance(min_zoom, bool) or not 0 <= min_zoom <= 22:
        errors.append("min_zoom is not a map zoom")
    if not is_box(manifest.get("bbox")):
        errors.append("dataset bbox is not a valid box")
    rows = 0
    boxes: list[list[float]] = []
    seen: set[str] = set()
    for partition in manifest.get("partitions", []):
        pid = partition.get("id")
        at = f"partition {pid}"
        if not isinstance(pid, str) or not CELL_ID.fullmatch(pid):
            errors.append(f"{at}: invalid id")
        elif pid in seen:
            errors.append(f"duplicate partition id {pid}")
        seen.add(pid)
        bbox = partition.get("bbox")
        if not is_box(bbox):
            errors.append(f"{at}: invalid bbox")
        else:
            boxes.append(bbox)
            if bbox[0] < 100 or bbox[1] < 6 or bbox[2] > 118 or bbox[3] > 25:
                errors.append(f"{at}: bbox leaves the Vietnam sanity box")
            dataset_bbox = manifest.get("bbox")
            if is_box(dataset_bbox) and not (
                bbox[0] >= dataset_bbox[0] - 1e-9
                and bbox[1] >= dataset_bbox[1] - 1e-9
                and bbox[2] <= dataset_bbox[2] + 1e-9
                and bbox[3] <= dataset_bbox[3] + 1e-9
            ):
                errors.append(f"{at}: bbox is outside the dataset bbox")
            if isinstance(pid, str) and CELL_ID.fullmatch(pid) and not boxes_intersect(bbox, cell_bbox(pid)):
                errors.append(f"{at}: bbox does not intersect its quadtree cell")
        url = partition.get("url", "")
        parsed = urlparse(url)
        segments = [unquote(segment) for segment in parsed.path.split("/")]
        if stage == "local":
            if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost") or parsed.port is None or parsed.query or parsed.fragment or ".." in segments or version not in segments:
                errors.append(f"{at}: invalid local URL")
        elif not isinstance(url, str) or not url.startswith("https://") or any(token in url.lower() for token in ("/latest/", "@latest", "@main", "@master")):
            errors.append(f"{at}: published URL is not immutable https")
        if not isinstance(partition.get("sha256"), str) or not HEX64.fullmatch(partition["sha256"]):
            errors.append(f"{at}: invalid sha256")
        size = partition.get("bytes")
        count = partition.get("rows")
        if not isinstance(size, (int, float)) or isinstance(size, bool) or not math.isfinite(size) or not 0 < size <= MAX_SHARD_BYTES:
            errors.append(f"{at}: bytes must be in 1..{MAX_SHARD_BYTES}")
        if not isinstance(count, (int, float)) or isinstance(count, bool) or not math.isfinite(count) or count <= 0:
            errors.append(f"{at}: rows must be positive")
        elif isinstance(size, (int, float)) and count > size:
            errors.append(f"{at}: rows cannot exceed bytes")
        if partition.get("crs") != "OGC:CRS84":
            errors.append(f"{at}: crs must be OGC:CRS84")
        if partition.get("format") != "GeoParquet":
            errors.append(f"{at}: format must be GeoParquet")
        if not partition.get("license"):
            errors.append(f"{at}: license is empty")
        if not partition.get("source_release"):
            errors.append(f"{at}: source_release is empty")
        expected_kind = "oversize" if isinstance(pid, str) and pid.startswith("L") else "regular"
        if partition.get("kind") is not None and partition["kind"] != expected_kind:
            errors.append(f"{at}: kind disagrees with its id prefix")
        for key in ("density", "min_zoom", "max_zoom"):
            value = partition.get(key)
            if value is not None and (not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value)):
                errors.append(f"{at}: {key} must be finite when present")
        for key in ("min_zoom", "max_zoom"):
            value = partition.get(key)
            if isinstance(value, (int, float)) and math.isfinite(value) and not 0 <= value <= 22:
                errors.append(f"{at}: {key} is not a map zoom")
        if isinstance(partition.get("min_zoom"), (int, float)) and isinstance(partition.get("max_zoom"), (int, float)) and partition["min_zoom"] > partition["max_zoom"]:
            errors.append(f"{at}: min_zoom cannot exceed max_zoom")
        rows += count if isinstance(count, (int, float)) else 0
    if rows != manifest.get("rows"):
        errors.append("dataset rows do not equal the sum of partition rows")
    if boxes and is_box(manifest.get("bbox")) and any(abs(a - b) > 1e-9 for a, b in zip(union_boxes(boxes), manifest["bbox"])):
        errors.append("dataset bbox does not equal the union of partition bboxes")
    if errors:
        raise ValueError(f"{manifest.get('dataset', '<unknown>')}: " + "; ".join(errors))


def minimal_ir_source(path: Path) -> dict:
    pf = pq.ParquetFile(path)
    fields = [{"data_type": column_type(field), "name": field.name} for field in pf.schema_arrow]
    return {
        "format": "geo_parquet",
        "op": "source",
        "schema": {"fields": fields, "geometry_columns": [{"crs": "ogc_crs84", "geometry_type": "unknown", "name": "geometry"}]},
        "statistics": {"row_count": pf.metadata.num_rows, "row_groups": pf.metadata.num_row_groups, "total_bytes": path.stat().st_size},
        "uri": str(path),
    }


def describe_dataset(dataset: str, manifest: dict, files: list[Path], ir_source_fn) -> dict:
    representative = min(files, key=lambda path: (path.stat().st_size, path.name))
    first = pq.ParquetFile(files[0])
    row_groups = 0
    geometry_types: set[str] = set()
    for path in files:
        pf = pq.ParquetFile(path)
        row_groups += pf.metadata.num_row_groups
        metadata = pf.metadata.metadata or {}
        if b"geo" in metadata:
            geo = json.loads(metadata[b"geo"])
            geometry_types.update(geo.get("columns", {}).get("geometry", {}).get("geometry_types") or [])
    geometry_type = GEOMETRY_NAMES.get(next(iter(geometry_types)), "unknown") if len(geometry_types) == 1 else "unknown"
    nodes = ir_source_fn({dataset: representative})
    node = nodes[dataset]
    node["uri"] = f"gf://dataset/{dataset}"
    stats = node.setdefault("statistics", {})
    stats["row_count"] = manifest["rows"]
    stats["row_groups"] = row_groups
    stats["total_bytes"] = sum(p["bytes"] for p in manifest["partitions"])
    if isinstance(stats.get("bbox"), dict):
        x0, y0, x1, y1 = manifest["bbox"]
        stats["bbox"] = {"crs": "ogc_crs84", "max_x": x1, "max_y": y1, "min_x": x0, "min_y": y0}
    return {
        "id": dataset,
        "format": "GeoParquet",
        "size_bytes": stats["total_bytes"],
        "rows": manifest["rows"],
        "row_groups": row_groups,
        "crs": "OGC:CRS84",
        "crs_known": True,
        "geometry_column": "geometry",
        "geometry_type": geometry_type,
        "bbox": manifest["bbox"],
        "has_covering": True,
        "covering_inferred": True,
        "modified": None,
        "columns": [{"name": field.name, "type": column_type(field)} for field in first.schema_arrow],
        "file": "",
        "row_group_stats": [],
        "partitioned": {"dataset": dataset, "min_zoom": manifest["min_zoom"]},
        "ir_source": node,
    }


def catalog_entry(dataset: str, old: dict, manifest: dict, version: str, coverage_bbox: list[float], coverage_name: str = COVERAGE_NAME) -> dict:
    note = "The pilot data are spatially partitioned shards of the Overture release."
    old_notes = old.get("notes") or ""
    return {
        "id": dataset,
        "title": old["title"],
        "group": old["group"],
        "provider": old["provider"],
        "license": old["license"],
        "coverage": {"name": coverage_name, "bbox": coverage_bbox},
        "crs": old["crs"],
        "geometry_type": old["geometry_type"],
        "format_normalized": old["format_normalized"],
        "source_ids": [dataset],
        "present": True,
        "files": [{"path": f"{version}/{dataset}/partitions.json", "size_bytes": sum(p["bytes"] for p in manifest["partitions"]), "rows": manifest["rows"]}],
        "raster": None,
        "quality": {"rows": manifest["rows"]},
        "notes": (old_notes + " " + note).strip(),
    }


def province_overview(files: list[Path]) -> dict | None:
    """Render-only country view: the land provinces of the admin shards, simplified. ``None`` when the shards hold none.

    Analytics never read this file (ADR-017 decision 6); it only draws the zoom levels where the admin layer itself is gated.
    """

    features = []
    for path in files:
        schema = pq.ParquetFile(path).schema_arrow
        if not {"id", "name", "subtype", "is_land", "geometry"} <= set(schema.names):
            continue
        table = pq.read_table(path, columns=["id", "name", "subtype", "is_land", "geometry"])
        for row in table.to_pylist():
            if row["subtype"] != "region" or not row["is_land"]:
                continue
            from shapely import from_wkb  # only needed when there is something to draw
            from shapely.geometry import mapping

            shape = from_wkb(bytes(row["geometry"])).simplify(OVERVIEW_TOLERANCE_DEG, preserve_topology=True)
            geometry = mapping(shape)
            geometry["coordinates"] = _rounded(geometry["coordinates"])
            features.append({"type": "Feature", "properties": {"id": row["id"], "name": row["name"]}, "geometry": geometry})
    if not features:
        return None
    features.sort(key=lambda feature: feature["properties"]["id"])
    return {"type": "FeatureCollection", "features": features}


def _rounded(value):
    if isinstance(value, (int, float)):
        return round(value, 4)
    return [_rounded(item) for item in value]


def make_pack(args: argparse.Namespace, ir_source_fn=None) -> dict:
    base_url = validate_base_url(args.mode, args.base_url, args.commit)
    regions = json.loads(args.regions.read_text(encoding="utf-8"))
    region_boxes = list(regions["regions"].values())
    coverage_bbox = union_boxes(region_boxes)
    dataset_dirs = sorted(path for path in args.build.iterdir() if path.is_dir() and (path / "partitions.json").is_file())
    if not dataset_dirs:
        raise ValueError(f"no dataset manifests found under {args.build}")
    args.out.mkdir(parents=True, exist_ok=True)
    staged_manifests: list[dict] = []
    source_inputs: dict[str, tuple[dict, list[Path]]] = {}
    version: str | None = None
    total_bytes = total_rows = total_shards = 0
    for dataset_dir in dataset_dirs:
        build_manifest = json.loads((dataset_dir / "partitions.json").read_text(encoding="utf-8"))
        dataset = build_manifest["dataset"]
        if dataset not in OLD_MANIFESTS:
            raise ValueError(f"no catalog mapping for dataset {dataset}")
        if dataset != dataset_dir.name:
            raise ValueError(f"dataset directory {dataset_dir.name} disagrees with manifest id {dataset}")
        if version is None:
            version = build_manifest["data_version"]
        elif version != build_manifest["data_version"]:
            raise ValueError("all dataset manifests must have the same data_version")
        files: list[Path] = []
        rewritten = json.loads(json.dumps(build_manifest))
        rewritten["partitions"] = sorted(rewritten["partitions"], key=lambda p: p["id"])
        for partition in rewritten["partitions"]:
            leaf = partition["id"]
            source = dataset_dir / f"{leaf}.parquet"
            if not source.is_file() or sha256(source) != partition["sha256"] or source.stat().st_size != partition["bytes"]:
                raise ValueError(f"{dataset}/{leaf}: shard does not match its build manifest")
            target = args.stage / version / dataset / f"{leaf}.parquet.zip"
            immutable_write(target, source.read_bytes(), args.overwrite)
            if sha256(target) != partition["sha256"]:
                raise ValueError(f"{target}: staged sha256 verification failed")
            partition["url"] = f"{base_url}{version}/{dataset}/{leaf}.parquet.zip"
            files.append(source)
        validate_manifest(rewritten, args.mode)
        manifest_bytes = (json.dumps(rewritten, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
        staged_manifest_path = args.stage / version / dataset / "partitions.json"
        immutable_write(staged_manifest_path, manifest_bytes, args.overwrite)
        staged_manifests.append(rewritten)
        source_inputs[dataset] = (rewritten, files)
        total_bytes += sum(p["bytes"] for p in rewritten["partitions"])
        total_rows += rewritten["rows"]
        total_shards += len(rewritten["partitions"])
    assert version is not None

    if ir_source_fn is None:
        if args.no_rust:
            ir_source_fn = lambda paths: {sid: minimal_ir_source(path) for sid, path in paths.items()}
        else:
            import ir_sources
            ir_source_fn = ir_sources.ir_source_nodes
    sources = [describe_dataset(dataset, manifest, files, ir_source_fn) for dataset, (manifest, files) in sorted(source_inputs.items())]
    write_json(args.out / "sources.json", {"sources": sources}, compact=True)

    existing_catalog = json.loads((args.repo / "data/public-demo/catalog.json").read_text(encoding="utf-8"))
    catalog_datasets = []
    for dataset, (manifest, _) in sorted(source_inputs.items()):
        old = json.loads((args.repo / "data/manifests" / f"{OLD_MANIFESTS[dataset]}.json").read_text(encoding="utf-8"))
        catalog_datasets.append(catalog_entry(dataset, old, manifest, version, coverage_bbox, regions.get("coverage_name", COVERAGE_NAME)))
    write_json(
        args.out / "catalog.json",
        {"datasets": catalog_datasets, "attributions": existing_catalog["attributions"], "errors": [], "start_view": {"kind": "vietnam"}},
        sort_keys=False,
    )

    datasets = {}
    for manifest in sorted(staged_manifests, key=lambda value: value["dataset"]):
        dataset = manifest["dataset"]
        path = args.stage / version / dataset / "partitions.json"
        manifest_url = f"{base_url}{version}/{dataset}/partitions.json"
        if args.bundle_manifests:
            # the manifests travel with the app: they name commit-pinned data URLs, so they cannot live in that same commit
            bundled = args.out / "partitions" / f"{dataset}.json"
            bundled.parent.mkdir(parents=True, exist_ok=True)
            bundled.write_bytes(path.read_bytes())
            manifest_url = f"demo/partitions/{dataset}.json"
        datasets[dataset] = {
            "manifest_url": manifest_url,
            "sha256": sha256(path),
            "bytes": path.stat().st_size,
            "rows": manifest["rows"],
            "partitions": len(manifest["partitions"]),
            "bbox": manifest["bbox"],
            "min_zoom": manifest["min_zoom"],
        }
    host = {"kind": "local" if args.mode == "local" else "jsdelivr-github", "base_url": base_url, "range": True}
    if args.mode == "published":
        host["commit"] = args.commit.lower()
    pack = {
        "schema": 3,
        "pack": "geofabric-public-demo-pilot",
        "version": version,
        "overture_release": regions["overture_release"],
        "license": LICENSE,
        "attribution": "attribution.html",
        "files": {},
        "datasets": datasets,
        "total_bytes": total_bytes,
        "host": host,
        "note": NOTE,
    }
    if args.built_at:
        pack["built_at"] = args.built_at
    if "overture_admin" in source_inputs:
        overview = province_overview(source_inputs["overture_admin"][1])
        if overview is not None:
            relative = f"{version}/overview/provinces.geojson"
            content = (json.dumps(overview, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
            immutable_write(args.stage / relative, content, args.overwrite)
            pack["overview"] = {
                "url": base_url + relative,
                "dataset": "overture_admin",
                "max_zoom": datasets["overture_admin"]["min_zoom"],
                "features": len(overview["features"]),
                "bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
    write_json(args.out / "pack.json", pack)
    write_json(args.out / "_validate_manifests.json", {"stage": args.mode, "manifests": staged_manifests})
    print(f"datasets={len(staged_manifests)} shards={total_shards} rows={total_rows} total_mb={total_bytes / 1_000_000:.2f} base_url={base_url} mode={args.mode}")
    return pack


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--build", type=Path, required=True)
    parser.add_argument("--stage", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--mode", choices=("local", "published"), required=True)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--commit")
    parser.add_argument("--regions", type=Path, default=ROOT / "data/pilot/regions.json")
    parser.add_argument("--repo", type=Path, default=ROOT)
    parser.add_argument("--built-at")
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--no-rust", action="store_true")
    parser.add_argument("--bundle-manifests", action="store_true", help="write the partition manifests next to the pack and point it at them")
    return parser


def main(argv: list[str] | None = None) -> int:
    make_pack(_parser().parse_args(argv))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
