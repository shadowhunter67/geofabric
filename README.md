# GeoFabric

**An experimental, browser-first spatial runtime for cloud-native geospatial data.** A logical plan (the *PlanGraph*, a versioned Spatial IR) is planned once and runs on interchangeable engines: **DuckDB-Wasm in your browser**, DuckDB on a server, or PostGIS. The server is optional. PostGIS is optional.

**▶ Live demo: <https://shadowhunter67.github.io/geofabric/>** — runs entirely in your browser (DuckDB-Wasm), nothing to install.

> Status: **alpha / experimental.** It is a research-grade runtime with real correctness evidence (cross-engine result equality, an independent oracle for the metric-distance demo), not a production product. See [Known limits](#known-limits).

## What can I try right now?

Open the **public demo** (no install, no account, nothing runs on a server): a real map of Vietnam with **real Overture buildings, roads, places and boundaries** in three pilot windows (Da Nang, Buon Ma Thuot, Can Tho), queried by **DuckDB-Wasm in your own browser**, reading GeoParquet by HTTP Range requests (only the parts a view needs).

- pan/zoom: the visible buildings are queried live (a spatially representative sample is drawn when a view holds more than the draw budget; counts are always the full logical count),
- click a feature to inspect it, filter by an attribute, count by a category,
- switch Vietnamese / English; switch to **Developer** mode to see the PlanGraph, the generated SQL, the planner's view and which engines this deployment has. Developer's *Execution* tab is a one-screen overview: metric cards that say whether each number was **observed** or only **estimated**, the numbered steps of the run, the planner's recommendation with the data it expects to touch, and the first rows, the timing profile and the latest log lines (each opens its full tab).

Analyses that need a server (metric distance such as "buildings within 200 m of main roads", spatial joins, exact intersection) are shown as disabled with the reason: *"This analysis requires GeoFabric Server."* They are never approximated.

The interface is a compact dark dashboard: a data panel grouped by theme (buildings, transport, administrative, places, land use) with per-layer visibility, opacity and *zoom to layer*, the map, and a bottom panel with Query / Results / Execution / Profile / Logs. It uses its own icon set of 33 line icons drawn from GIS primitives (a round vertex dot is its signature). *Zoom to layer* never trusts a bad extent: an extent that leaves Vietnam's bounding box falls back to the reviewed Vietnam start view instead of zooming out to a region.

| Explorer (Vietnamese) | Developer (English) |
|---|---|
| ![Explorer](docs/static-demo-explorer-vi.png) | ![Developer](docs/static-demo-developer.png) |

## How it fits together

```
                       GeoFabric UI  (MapLibre, Explorer / Developer, vi / en)
                              |
                          PlanGraph        versioned Spatial IR (0.3): the same plan everywhere
                              |
                           Planner         observable decisions: capabilities, cost, risk, health
                  /           |            \
          DuckDB-Wasm      DuckDB         PostGIS             <- execution engines (replaceable adapters)
           (browser)      (server)        (server)
              |              |               |
     GeoParquet / PMTiles    files        database            <- data
        by HTTP range request
```

* **Static public demo** = the browser branch only: UI + MapLibre + DuckDB-Wasm + public GeoParquet. No gateway, no database, no tunnel.
* **Full stack** = the optional server branches behind the same plan and planner.

Three supported deployment profiles (details in [docs/deployment-profiles.md](docs/deployment-profiles.md)):

| Profile | What runs | Needs |
|---|---|---|
| **A. Static browser** (the public demo) | UI + MapLibre + DuckDB-Wasm + cloud-native data | any static host (GitHub Pages) |
| **B. Local full stack** | UI + Gateway + DuckDB server (+ optional PostGIS) | Rust, Node, Python on your machine |
| **C. Self-hosted server** | Gateway + server engines + your storage (+ optional PostGIS) | your infrastructure (not packaged here) |

## Run it yourself

### Static browser profile (what is deployed)

```
cd web
npm ci
GF_BASE=/geofabric/ npm run build:static            # a sub-path host such as GitHub Pages
node scripts/pages-like-server.mjs dist 4190        # then open http://127.0.0.1:4190/geofabric/
```

The app is static (GitHub Pages). Its data (27 MB of plain GeoParquet in versioned `v1/` files, SHA-256 per file in `data/public-demo/pack.json`, the source of truth) lives in a dedicated ODbL repository, [shadowhunter67/geofabric-demo-data](https://github.com/shadowhunter67/geofabric-demo-data), not in this repository's history; it is read by **HTTP Range requests** from a commit-pinned jsDelivr URL named in that manifest (`gcore.jsdelivr.net/gh/<owner>/<repo>@<commit>/…`): DuckDB-Wasm fetches only the row groups a query needs (measured on the live site: 32 ranged `206` responses and 4.2 MB of a 13.7 MB file for the first view, no whole-file download). `data/scripts/publish_demo_data.py` (generate → validate → checksums → immutable version → verify range/CORS → manifest; see [docs/public-demo.md](docs/public-demo.md)) verifies the host with real requests before the manifest is written, and the deploy workflow re-verifies it from the GitHub runner. Build without a remote host (`python data/scripts/fetch_demo_data.py`, then `GF_DEMO=bundle`) and the data is bundled and read whole instead.

### Local full stack (Windows, one-time setup)

Prerequisites: Rust ≥ 1.99, Node ≥ 24, Python ≥ 3.12.

```
python tools/duckdb_prebuilt.py     # downloads libduckdb, checks the sha256 pinned in tools/duckdb-prebuilt.lock.json
export DUCKDB_LIB_DIR="<printed dir>"; export PATH="$DUCKDB_LIB_DIR:$PATH"
cd web && npm ci && npm run build && cd ..
cargo run -p geo-gateway --no-default-features -- --data benchmarks/data --port 8787   # then open http://127.0.0.1:8787
```

`start-ui.bat` does the same on Windows. Real data (optional, ~1.5 GB, public Overture release, never committed): see [data/README.md](data/README.md). The first run of the DuckDB adapter downloads DuckDB's `spatial` extension once.

### Optional: PostGIS

PostGIS is an *optional* engine, verified live against PostgreSQL 16.9 / PostGIS 3.6.2 (strict data parity, 17 plans identical to DuckDB, an independent oracle for the 200 m metric demo): [docs/postgis.md](docs/postgis.md), [ADR-013](adr/ADR-013-postgis-engine.md). Nothing in the static demo or the default stack needs it; it is off unless you configure it.

## Checks

```
cargo test --workspace --no-default-features          # Rust (live PostgreSQL tests skip without a server: a skip is not evidence)
python tools/arch_check.py                            # dependency-boundary rules from the Constitution
cd web && npm run typecheck && npm test               # TypeScript unit tests
cd web && npx playwright test -c playwright.static.config.ts   # static-mode browser tests (no gateway, no PostGIS)
```

## Principles

[CONSTITUTION.md](CONSTITUTION.md) (the invariants), [AGENTS.md](AGENTS.md), [docs/vision.md](docs/vision.md), [rfcs/](rfcs/), [adr/](adr/). Highlights: CRS and units are never implicit; GeoJSON is only a boundary format; the IR does not depend on any engine; every optimization needs benchmark evidence; the planner's decisions are observable; AI never executes unvalidated SQL.

## Data, licences and privacy

* **Code:** MIT OR Apache-2.0 ([LICENSE-MIT](LICENSE-MIT), [LICENSE-APACHE](LICENSE-APACHE)).
* **Data:** the demo pack is a small **derived database of [Overture Maps](https://overturemaps.org) data**, which includes OpenStreetMap-derived data under the **ODbL** (share-alike). It carries the required attributions, shown on the map and in [docs/DATA-LICENSES.md](docs/DATA-LICENSES.md). The pack is offered under the ODbL; the code licence does not apply to it.
* **Basemap:** OpenFreeMap / OpenMapTiles / OpenStreetMap, attribution shown on the map. The basemap host can see which map tiles you view.
* **External hosts the public demo contacts:** the static host (GitHub Pages), the data host (jsDelivr, serving the `geofabric-demo-data` repository's `v1/` files by commit), the basemap host (OpenFreeMap) and DuckDB's extension CDN (`extensions.duckdb.org`, the `parquet` extension code, on first use). If the data host is unreachable the affected layer says so ("This layer's data could not be loaded") and the other layers keep working; if the basemap host is unreachable the data draws on a plain background; if the extension CDN is unreachable queries fail. Nothing works offline.
* **No analytics, no cookies, no tracking.** Your queries run in your browser; nothing about them is sent anywhere. See [SECURITY.md](SECURITY.md).

## Known limits

* The browser engine runs a subset of the plan (scan, filter, bbox, aggregate, project, sort, limit). Metric distance, spatial joins and exact intersection need a server engine.
* The planner's cost model is calibrated for DuckDB; PostGIS has no calibrated cost model (the planner never picks it on predicted cost).
* One development machine produced all measurements; the public demo's pack is three pilot windows (Da Nang, Buon Ma Thuot, Can Tho; 120 MB).
* **Vietnam-wide coverage is not deployed.** The demo opens on the whole country, but only draws province outlines there; detailed data exists in three pilot windows (Da Nang, Buon Ma Thuot, Can Tho), on spatially partitioned shards (adaptive quadtree, shards under 20 MB, the browser reads only the shards the view needs; see `adr/ADR-017-vietnam-public-data-partitioning.md`, status *Proposed*). A national build is estimated at up to about 6 GB of source data and has no host yet; the catalog does not claim national coverage.
* Not production-ready, not a distributed system, not a universal GIS: it is a runtime for studying one plan on several engines with evidence.

## Contributing and security

[CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md)

---

*Tiếng Việt:* GeoFabric là lớp chạy GIS thử nghiệm, ưu tiên trình duyệt: cùng một kế hoạch truy vấn (PlanGraph) chạy trên DuckDB-Wasm ngay trong trình duyệt, trên DuckDB máy chủ hoặc PostGIS. Bản demo công khai chạy hoàn toàn trên trình duyệt, không cần cài đặt; máy chủ và PostGIS chỉ là tuỳ chọn.
