# ADR-017: Vietnam public data partitioning

Status: **Proposed** (2026-11-02). The scheme below is chosen on measurements from the southern-Vietnam buildings; it becomes Accepted only after the pilot proves it end to end (viewport lookup, range reads, cache, startup budget) and the hosting question is settled. Related: ADR-013 (LogicalDataset -> PhysicalSource), ADR-014 (static browser profile), ADR-012 (render sampling).

## Problem

The public demo reads one 0.08 x 0.07 degree window of central Ho Chi Minh City (27.7 MB). It reads as "a test area", not "GeoFabric covers Vietnam". A single national GeoParquet per layer is not an option (several GB; one row-group scan can open most of it), and a country-wide download at startup contradicts the browser-first thesis.

## Evidence (measured, not assumed)

Southern Vietnam buildings (`overture_buildings_vn_south`, Overture 2026-09-23.1): **15,453,032 rows, 1.45 GB, 94 bytes per row**, bbox 105.0-108.0 E, 8.6-12.0 N. Shard-size balance of each candidate scheme (estimated at 94 bytes per row; "shards" = non-empty cells):

| scheme | shards | min / median / P90 / max MB | > 25 MB | > 50 MB |
|---|---|---|---|---|
| uniform grid 0.05 deg | 2,797 | 0.00 / 0.33 / 1.19 / 8.8 | 0 | 0 |
| uniform grid 0.1 deg | 754 | 0.00 / 1.34 / 4.50 / 24.2 | 0 | 0 |
| uniform grid 0.2 deg | 217 | 0.00 / 4.76 / 15.4 / 69.3 | 7 | 1 |
| uniform grid 0.25 deg | 148 | 0.00 / 6.78 / 24.0 / 100.9 | 14 | 2 |
| uniform grid 0.5 deg | 48 | 0.00 / 18.8 / 62.4 / 218.3 | 20 | 11 |
| **adaptive quadtree, leaf <= 25 MB** | **138** | **1.90 / 8.96 / 20.3 / 24.7** | **0** | **0** |
| adaptive quadtree, leaf <= 10 MB | 331 | 0.01 / 4.17 / 7.68 / 9.94 | 0 | 0 |
| province (the only 4 land-province polygons present in the local admin file) | 4 | 158 / 169 / 238 / 264 | 4 | 4 |

Uniform grids cannot be balanced: the same cell is 0 MB in the sea and 100+ MB in the city, so either many near-empty shards (more requests, more manifest) or oversized ones. Province partitioning is rejected on the numbers alone: even with only four provinces every shard is 160-260 MB, over every hosting and range-read budget, and it would need sub-sharding anyway. H3/S2-style cells share the uniform grids' imbalance (density is the cause, not the cell shape); they were analysed, not built.

## Decision (proposed)

1. **Adaptive quadtree**, leaf budget 25 MB (initial experiment, not a hard gate), with a stable quadkey-style id per leaf. Features are assigned to the leaf containing their bbox centre (each feature is in exactly one shard, so a union over shards never duplicates); a shard's `bbox` is its data extent, so features that straddle a cell border are still found.
2. `partition_scheme` (`quadtree-v1`) is versioned independently of the data version (`v2`). A re-partition creates a new scheme and new URLs; published URLs never change.
3. **Manifest hierarchy**: root manifest -> one manifest per dataset -> partition entries (`id, bbox, url, bytes, sha256, format, crs, rows, license, source_release`). The schema, the validation rules (duplicate ids, checksums, commit-pinned https URLs, outlier boxes, row totals) and the viewport lookup are implemented and tested in `web/src/static/partitions.ts`.
4. **Logical vs physical**: the plan names the logical dataset; the static runtime resolves it to the shards of the current view. No IR change. Shard ids are never shown to the user.
5. **Zoom policy before lookup**: a dataset has a `min_zoom`; below it no shard is opened (country and regional views read only the admin layer). Above it, at most a bounded number of shards are fetched (the nearest to the view centre when over budget, reported as partial, never as complete).
6. Rendering overviews (PMTiles for roads/POI/admin) are a separate, render-only path; analytics always run on the GeoParquet shards.

## Hosting constraints found (to be settled before any national push)

* jsDelivr refuses GitHub files over **50 MB** (shards <= 25 MB are fine).
* GitHub recommends repositories under 1 GB and strongly under 5 GB; a hard block applies to single files over 100 MiB. The southern buildings alone are 1.45 GB, so a national buildings layer is likely a multi-GB repository. The national size is **not yet measured**; this is a stop condition for publishing, not for building the pilot.
* If GitHub plus jsDelivr cannot hold the national volume, the alternatives (object storage such as R2, with range support and CORS) need a cost and billing decision from the owner before anything is enabled.

## Consequences / open items

* Pilot first (Hanoi, Ho Chi Minh City, Da Nang, Buon Ma Thuot, a Mekong Delta area), then national generation.
* The national feature counts and sizes per dataset are unknown until a metadata-only count against the Overture release is run.
* The existing admin file has only four land-province polygons; national administrative coverage must be re-extracted before it can be claimed.

## Pilot end-to-end evidence (2026-12-01)

Static bundle, pilot pack (5 datasets, 45 shards, 484.54 MB), local Range server, system Chrome, one machine. Specs: `web/e2e-pilot/` (`web/playwright.pilot.config.ts`); raw numbers in `data/quality/pilot_v2/`.

| item | result |
|---|---|
| viewport lookup | 51/51 oracle windows: selected shards, row count and id hash equal the unpartitioned oracle (21 windows span several shards, up to 3); no unselected shard fetched |
| zoom gate | country-scale buildings view refused (`zoom_in_required`), no shard opened; a window outside the pilot is `empty` |
| startup data | 20.8 KB (one partition manifest), no shard |
| first city view (buildings, zoom 15.5) | Hanoi 7.05 MB of an 8.8 MB shard; Da Nang 12.5 MB of a 20.8 MB shard (range reads) |
| repeat view | `no-store`: downloaded again (7.05 MB); `immutable`: 0 bytes |
| query time in the oracle run | median 182 ms, P90 394 ms, max 1.7 s (loopback network, so not a WAN figure) |

Open before this ADR can be Accepted: hosting (a published, commit-pinned host has not been exercised), national size, national admin coverage, a country view that shows a data layer (the opening view draws none), and read efficiency of the first view (row groups of 26,624 rows make a neighbourhood window read most of a shard).

## Pilot, second pass (2026-12-01)

Supersedes the open items of the first pass where it says so. Same machine and method.

**Country view.** The pack now carries `overview`: the 34 land provinces of the admin shards, simplified to about 400 m (214 KB GeoJSON), drawn only below the admin layer's `min_zoom` (decision 6: render only, analytics never read it). Startup data is 235 KB. The pilot admin source is national, so the earlier remark that only four land-province polygons exist applies to the old Ho Chi Minh City file, not to the pilot.

**Following the camera.** A partitioned source re-runs when the camera leaves the view it was asked for (a gated country view counts), so moving between cities needs no click.

**Row-group size** (buildings, same 36 shards, ids and rows; all 51 oracle windows passed for every size):

| rows per group | layer MB | Hanoi first view | Da Nang first view | median query, building windows |
|---|---|---|---|---|
| 25,000 | 352.9 | 7.05 MB, 18 requests | 12.54 MB, 18 requests | 284 ms |
| **5,000** | 361.5 | 3.13 MB, 20 requests | 5.07 MB, 34 requests | 211 ms |
| 2,048 | 337.2 | 1.92 MB, 27 requests | 3.33 MB, 51 requests | 427 ms |

5,000 is chosen for the pilot buildings (`--row-group-size 5000`): most of the byte saving with far fewer requests than 2,048, which was also slower locally. Network latency was not emulated; the other layers keep 25,000. Repeat view with an `immutable` cache header: 0 bytes.

**National size (upper bound).** `data/quality/national_estimate.json`: compressed Overture row groups meeting seven coarse boxes over the mainland, release 2026-11-18.0, footers only: buildings 5.16 GB, roads 0.78 GB, places 0.21 GB, land use 0.09 GB, **6.24 GB** in total. It counts whole row groups and border areas of neighbouring countries, so the built layers will be smaller; how much smaller is not measured. Either way this is far above a GitHub repository (< 1 GB recommended).

**Release retention.** Overture release 2026-09-23.1, used by the pilot, is no longer in the public bucket (only 2026-10-21.0 and 2026-11-18.0 on 2026-12-01). `data/pilot/raw` cannot be fetched again; a national build means a new pinned release and a new data version.

Still open for Accepted: the hosting decision and one exercise against the published host.

## Correction: jsDelivr limits (2026-12-01)

The 50 MB figure in "Hosting constraints" is not the documented limit. The jsDelivr README, section "Restrictions" (https://github.com/jsdelivr/jsdelivr#restrictions, read 2026-12-01): "Packages larger than 150 MB or single files larger than 20 MB (in the case of GitHub) are not supported by default"; a higher limit is requested by opening an issue there. The pilot as built is 493 MB with 7 files over 20 MB (largest 29.1 MB), so it **cannot be published on GitHub + jsDelivr under the default limits** and was not published. The 25 MB leaf budget (decision 1) and `MAX_SHARD_BYTES` in `make_pilot_pack.py` are both above that file limit and have to follow whichever host is chosen. Splitting the data over several repositories to stay under the package limit was not done.

## Pilot published (2026-12-02)

Chosen after the correction above: a three-window pilot (Da Nang, Buon Ma Thuot, Can Tho) that fits GitHub + jsDelivr's default limits.

* **Data:** https://github.com/shadowhunter67/geofabric-pilot-data, commit `275e198bd9fc461c246a86dac93859b445e59994` (tag `v2`), ODbL 1.0, 26 data files, 120.7 MB in the package, largest file 14.4 MB. Served at `https://gcore.jsdelivr.net/gh/shadowhunter67/geofabric-pilot-data@<commit>/v2/...`.
* **App side:** `data/public-pilot/` (`pack.json`, `sources.json`, `catalog.json`, `partitions/*.json`). The partition manifests name the data commit, so they ship with the app rather than in that commit. Reproduce: `subset_pilot.py` -> `build_partitions.py` (target 15 MB, hard cap 19.5 MB; buildings with 5,000-row groups) -> `make_pilot_pack.py --mode published --bundle-manifests`.
* **Host check:** all 26 files on the pinned URLs: ranged HEAD and GET answer 206 with a matching `Content-Range`, no `Content-Encoding`, CORS allows the Pages origin, Parquet magic at both ends, SHA-256 of the served bytes equals the manifest (`data/quality/pilot_v2/host_verification.json`). A cold edge needed about two minutes for the last files.
* **End to end over the CDN:** the app served locally with its data read from jsDelivr: 33/33 (31 oracle windows from the three regions, the zoom gate and the empty window). Query time over the real network: median 1.18 s, P90 2.7 s, max 3.7 s (a single machine; the first read of a cold edge is included).
* **Not done:** the public Pages site still shows the Ho Chi Minh City demo. Switching it to the pilot is a separate decision (`pages.yml`, `GF_DEMO_DIR=data/public-pilot`).

ADR-017 stays Proposed: one host exercised, 120 MB is a pilot, not the country.
