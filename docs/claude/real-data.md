# Vietnam demo data pack (2026-10-16) - working notes

Report: `REPORT-GEOFABRIC-REAL-DATA-INTEGRATION.md`. Licences: `docs/DATA-LICENSES.md`.

## Commands (repo root; Python = `benchmarks/.venv/Scripts/python.exe`: duckdb + pyarrow)
- `python data/scripts/geo_data.py list | validate | verify [id] | report [id] | seal <id> <paths>`
- `python data/scripts/geo_data.py bootstrap "Ho Chi Minh City" --run [--only id ...] [--dry-run]` -> roads, places, boundaries, land use, DEM (~0.2 GB). Skips what already verifies.
- `... bootstrap "Southern Vietnam" --run` -> Overture buildings (1.45 GB, ~15 min, S3 anonymous). Region names are the manifests' `coverage.name`.
- Gateway: `--data data/local --data benchmarks/data --manifests data/manifests --repo-root .` (several `--data`, first wins). `start-ui.bat` already passes them.
- Tests: `python -m unittest discover -s data/scripts/tests` (offline), `cargo test -p geo-gateway --no-default-features`, `npx playwright test data-pack map` (needs the pack, skips otherwise). Perf evidence: `PACK_PERF=1 npx playwright test pack-perf`.

## Facts that cost time
- Overture admin units here: province (region) + ward/commune (locality) + microhood/neighborhood; NO district tier (Vietnam's 2025 reform). Land and territorial-water rows are separate (`is_land`); the layer excludes `country` and water rows.
- Overture buildings: height, num_floors and every roof/facade field are 100 % null in this subset (see `data/quality/`). Nothing is invented; the Explorer inspector omits null rows.
- Overture land use had one 347 x 26 degree "marine national monument" polygon: excluded by an extent guard in the preset (documented in the manifest notes).
- CARTO free raster tiles now return an "API KEY REQUIRED" watermark; basemap = OpenFreeMap vector style (no key).
- OpenFreeMap's style puts a water label BEFORE roads and buildings: insert our layers before the first symbol layer AFTER the last geometry layer, not before the first symbol layer.
- IR: `Aggregate` drops geometry and cannot group by it, so "buildings near roads" = `near` (pairs) + `near_count` (distinct ids, two-level aggregate). Buffer on lon/lat uses an explicit ANGULAR distance (metres / 111320); error E-W about 1.9 % at 10.8 N. The gateway reports it in `approximation`. Proper metre buffers need a projected-CRS/Transform design (open RFC question).
- Gateway runs 2 queries at once and answers 429 `busy`; the UI retries and refreshes layers single-flight.
- Codex (gpt-5.6-terra via `codex exec -s read-only`, delivery mode): its sandbox cannot write files on this machine; it returns FILE/EDIT blocks, applied by a script (scratchpad `apply_delivery.py`, not in the repo). Its shell mangles non-ASCII (so Vietnamese strings and diacritics are written by Claude), and it truncates long answers (check that every promised file arrived; unit tests and some wiring edits were missing twice). Verify its test expectations by hand: three fixture expectations were wrong.
- npm: `geotiff@3.0.5` added to web/ (COG reading in the browser, range requests). Install note per the "document installs" rule.

## Pilot Việt Nam đầu-cuối (2026-12-01)

- Chạy: `npm run lowering` → `vite build --mode static --base /geofabric/ --outDir dist-pilot` → `GF_OUT=dist-pilot GF_DEMO_DIR=data/public-demo-pilot node scripts/copy-demo.mjs` → `npx playwright test -c playwright.pilot.config.ts` (cần `data/pilot/stage`, không chạy trong CI; cổng 8890 cố định).
- Gói pilot cục bộ có thể CŨ hơn script: `catalog.json` thiếu `start_view` làm bản đồ mở ở TP.HCM. Sinh lại bằng `make_pilot_pack.py` (đặt `CARGO_TARGET_DIR=C:/gf-target`).
- Mở ở toàn quốc thì lần chạy đầu bị chặn zoom; `S.zoomGated` khiến lần di chuyển bản đồ kế tiếp tự chạy lại (kể cả khi tắt live re-query).
- Đo cache: `page.route` của Playwright TẮT HTTP cache; chặn basemap bằng `--host-resolver-rules`.
- Bằng chứng: ADR-017 mục "Pilot end-to-end evidence".
- Gói pilot hiện dùng buildings `--row-group-size 5000` (các lớp khác 25.000). `make_pilot_pack.py` sinh thêm `v2/overview/provinces.geojson` (34 tỉnh, chỉ để vẽ dưới zoom 8; cần shapely).
- Overture 2026-09-23.1 đã bị gỡ khỏi bucket: `data/pilot/raw` là bản duy nhất, đừng xoá. Làm toàn quốc = release mới + data version mới.
- File cục bộ trong `data/manifests/` (postgis-sources.json) phải khai trong `geo_data.LOCAL_FILES`, nếu không `validate`/bootstrap lỗi.
- **Pilot công khai (2026-12-02):** repo dữ liệu `shadowhunter67/geofabric-pilot-data` (commit 275e198, 120,7 MB, 3 vùng Đà Nẵng/Buôn Ma Thuột/Cần Thơ); phía ứng dụng ở `data/public-pilot/`. Dựng lại: `subset_pilot.py` → `build_partitions.py` (target 15 MB, trần 19,5 MB) → `make_pilot_pack.py --mode published --bundle-manifests`; kiểm CDN: xem `data/quality/pilot_v2/host_verification.json`. Đầu vào/đầu ra nằm ở `data/pilot/public/` (raw/build/stage git-ignored). Bản 5 vùng cũ (493 MB) chỉ còn dùng cục bộ, KHÔNG công bố được (vượt 20 MB/file, 150 MB/gói của jsDelivr).
- Spec đầu-cuối đang trỏ oracle của 3 vùng; muốn chạy lại bản 5 vùng thì sinh oracle từ `data/pilot/regions.json`.
