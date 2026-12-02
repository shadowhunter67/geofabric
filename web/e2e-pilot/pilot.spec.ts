import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";

// The runtime (planner -> shard resolution -> DuckDB-Wasm over several shards) against the UNPARTITIONED oracle
// (data/scripts/pilot_oracle.py): for every window the same rows, and only shards the manifest says can hold them.

interface Window_ { id: string; dataset: string; region: string; kind: string; bbox: [number, number, number, number]; zoom: number; expected: { count: number; ids_sha256: string; shards: string[] } }
const oracle = JSON.parse(readFileSync(new URL("./oracle.json", import.meta.url), "utf8")) as { windows: Window_[] };

const LIMIT = 20_000; // the oracle never builds a window with more rows than this

const evidence: Record<string, unknown>[] = [];
let page: Page;
let requested: string[] = [];

test.beforeAll(async ({ browser }) => {
  page = await browser.newPage();
  await page.route(/tiles\.openfreemap\.org/, (r) => r.abort());
  page.on("request", (r) => requested.push(r.url()));
  await page.goto("./?e2e=1&mode=developer&lang=en");
  await page.waitForFunction(() => {
    const gf = (window as any).__gf;
    return gf && gf.state.cur && !gf.state.busy && gf.state.settling === false;
  }, undefined, { timeout: 90_000 });
});

test.afterAll(async () => {
  const out = new URL("../../data/quality/pilot_v2/", import.meta.url);
  mkdirSync(out, { recursive: true });
  writeFileSync(new URL("e2e.json", out), JSON.stringify({ schema: 1, windows: evidence }, null, 2) + "\n");
  await page?.close();
});

/** One analysis through the same boundary the UI uses: POST /api/query, then run the placement in DuckDB-Wasm. */
function run(w: { dataset: string; bbox: number[]; zoom: number }) {
  return page.evaluate(async ({ w, limit }) => {
    const sources = (await (await fetch("/api/sources")).json()).sources as { id: string }[];
    const source = sources.find((s) => s.id === w.dataset);
    if (!source) throw new Error(`no source ${w.dataset} in the pack: ${sources.map((s) => s.id).join(", ")}`);
    const t0 = performance.now();
    const res = await fetch("/api/query", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ source: source.id, kind: "features", bbox: w.bbox, crs: "OGC:CRS84", limit, view_zoom: w.zoom, browser: true }) });
    const plan = await res.json();
    if (!res.ok) return { status: res.status, error: String(plan.error), message: String(plan.message) };
    const out = await (window as any).__gf.resolvePlacement(plan);
    const ms = performance.now() - t0;
    const ids = (out.geojson?.features ?? []).map((f: any) => String(f.properties.id)).sort();
    const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(ids.join("\n")));
    const part = plan.physical.partitions[0];
    return {
      status: res.status, rows: out.rows_total as number, ids: ids.length as number, distinct: new Set(ids).size,
      ids_sha256: [...new Uint8Array(hash)].map((b) => b.toString(16).padStart(2, "0")).join(""),
      selected: [...part.selected_ids].sort() as string[], estimated_bytes: part.estimated_bytes as number,
      coverage: out.coverage?.state as string, urls: Object.values(plan.source_shards).flat().map((s: any) => s.url as string), ms,
    };
  }, { w, limit: LIMIT });
}

for (const w of oracle.windows) {
  test(`oracle: ${w.id}`, async () => {
    requested = [];
    const r = await run(w);
    evidence.push({ id: w.id, expected: w.expected, actual: r });
    expect(r, "the query is accepted").toMatchObject({ status: 200 });
    if (!("rows" in r)) return;
    expect(r.selected, "selected shards = every shard whose box meets the window").toEqual([...w.expected.shards].sort());
    expect(r.rows, "row count equals the unpartitioned oracle").toBe(w.expected.count);
    expect(r.distinct, "no feature is returned twice across shards").toBe(r.ids);
    expect(r.ids_sha256, "same feature ids as the unpartitioned oracle").toBe(w.expected.ids_sha256);
    expect(r.coverage).toBe("complete");
    // only the selected shards were touched for this dataset
    const touched = requested.filter((u) => u.includes(`/v2/${w.dataset}/`) && u.endsWith(".parquet.zip"));
    for (const u of touched) expect(r.urls, `unselected shard fetched: ${u}`).toContain(u);
  });
}

test("a country-scale view of the buildings is refused with 'zoom in' and opens no shard", async () => {
  requested = [];
  const r = await run({ dataset: "overture_buildings", bbox: [102, 8, 110, 23.5], zoom: 5 });
  expect(r).toMatchObject({ status: 422, error: "zoom_in_required" });
  expect(requested.filter((u) => u.includes("/v2/overture_buildings/") && u.endsWith(".parquet.zip"))).toEqual([]);
});

test("a window with no pilot data is an empty result, not an error and not a download", async () => {
  requested = [];
  const r = await run({ dataset: "overture_buildings", bbox: [112.0, 9.0, 112.01, 9.01], zoom: 15.5 });
  expect(r).toMatchObject({ status: 200, rows: 0, coverage: "empty", selected: [] });
});
