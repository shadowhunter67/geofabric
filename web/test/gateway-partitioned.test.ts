import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { initLowering } from "../src/engine/lowering.ts";
import { planRequest, type QueryReq, type StaticSource } from "../src/static/adapter.ts";
import { handle, newState, type DataManifest, type GatewayDeps } from "../src/static/gateway.ts";
import { PartitionCatalog } from "../src/static/physical.ts";
import { cellIdForPoint, type DatasetPartitions, type PartitionEntry } from "../src/static/partitions.ts";
import type { RunResp } from "../src/types.ts";
import type { BBox } from "../src/vietnam.ts";

await initLowering(readFileSync(new URL("../src/engine/generated/geo_lowering.wasm", import.meta.url)));

const fixtureSources = JSON.parse(readFileSync(new URL("../../crates/geo-plan/fixtures/requests/_sources.json", import.meta.url), "utf8")) as Record<string, Record<string, unknown>>;
const pinned = "0123456789abcdef0123456789abcdef01234567";

function manifest(dataset: string, west: number, south: number, count: number, bytes = 2_000_000): DatasetPartitions {
  const partitions: PartitionEntry[] = [];
  for (let i = 0; i < count; i++) {
    const x = i % 6, y = Math.floor(i / 6);
    const x0 = west + x * 0.0045, y0 = south + y * 0.0045;
    const bbox: BBox = [x0, y0, x0 + 0.003, y0 + 0.003];
    const id = cellIdForPoint(x0 + 0.0015, y0 + 0.0015, 13);
    partitions.push({
      id, bbox, url: `https://cdn.example/owner/data@${pinned}/v1/${dataset}/${id}.parquet`,
      bytes, sha256: (i + 1).toString(16).padStart(64, "0"), format: "GeoParquet", crs: "OGC:CRS84",
      rows: 100 + i, license: "ODbL-1.0", source_release: "2026-10-01.1",
    });
  }
  return {
    schema: 3, dataset, data_version: "v1", partition_scheme: "adaptive-quadtree-v1", min_zoom: 12,
    rows: partitions.reduce((sum, shard) => sum + shard.rows, 0),
    bbox: [Math.min(...partitions.map((p) => p.bbox[0])), Math.min(...partitions.map((p) => p.bbox[1])), Math.max(...partitions.map((p) => p.bbox[2])), Math.max(...partitions.map((p) => p.bbox[3]))],
    partitions,
  };
}

const hanoi = manifest("hanoi-buildings", 105.80, 21.00, 6);
const hcmc = manifest("hcmc-buildings", 106.68, 10.76, 6);

function source(id: string, dataset: string, uri = `logical/${id}`): StaticSource {
  return {
    id, size_bytes: 0, rows: 0, row_groups: 0, crs: "OGC:CRS84", geometry_column: "geometry", geometry_type: "polygon",
    bbox: null, columns: [], file: "", row_group_stats: [], partitioned: { dataset, min_zoom: 12 },
    ir_source: { ...fixtureSources.buildings, uri },
  };
}

function catalog(manifests: Record<string, DatasetPartitions>, calls?: Record<string, number>): PartitionCatalog {
  const out = new PartitionCatalog(async (url) => {
    if (calls) calls[url] = (calls[url] ?? 0) + 1;
    return structuredClone(manifests[url]);
  });
  for (const id of Object.keys(manifests)) out.register(id, { manifest_url: id });
  return out;
}

function deps(sources: StaticSource[], manifests: Record<string, DatasetPartitions>, range: boolean, calls?: Record<string, number>): GatewayDeps {
  const root: DataManifest = {
    version: "v1", host: { kind: "test", base_url: "https://cdn.example/", range }, files: {},
    datasets: Object.fromEntries(Object.keys(manifests).map((id) => [id, { manifest_url: id }])),
  };
  return { pack: { sources, catalog: {}, manifest: root }, fileUrl: (id) => `https://legacy.example/${id}.parquet`, partitions: catalog(manifests, calls) };
}

const req = (sourceId: string, bbox: BBox, over: Partial<QueryReq> = {}): QueryReq => ({ source: sourceId, kind: "features", bbox, crs: "OGC:CRS84", view_zoom: 13, ...over });
const body = async (q: QueryReq, d: GatewayDeps): Promise<RunResp> => {
  const reply = await handle("POST", "/api/query", q, d, newState());
  assert.equal(reply.status, 200, JSON.stringify(reply.body));
  return reply.body as RunResp;
};

test("the gateway isolates Hanoi and HCMC leaves while both datasets share one catalog", async () => {
  const d = deps([source("hn", hanoi.dataset), source("hcm", hcmc.dataset)], { [hanoi.dataset]: hanoi, [hcmc.dataset]: hcmc }, true);
  const hn = await body(req("hn", hanoi.bbox), d);
  const hcm = await body(req("hcm", hcmc.bbox), d);
  assert.ok(Object.values(hn.source_shards!)[0].every((shard) => hanoi.partitions.some((part) => part.id === shard.id)));
  assert.ok(Object.values(hcm.source_shards!)[0].every((shard) => hcmc.partitions.some((part) => part.id === shard.id)));
  assert.equal(hn.coverage?.state, "complete");
  assert.equal(hcm.coverage?.state, "complete");
});

test("view zoom gates before listing shards and the manifest is cached", async () => {
  const calls: Record<string, number> = {};
  const d = deps([source("hn", hanoi.dataset)], { [hanoi.dataset]: hanoi }, true, calls);
  const first = await handle("POST", "/api/query", req("hn", hanoi.bbox, { view_zoom: 11 }), d, newState());
  const second = await handle("POST", "/api/query", req("hn", hanoi.bbox, { view_zoom: 11 }), d, newState());
  for (const reply of [first, second]) {
    assert.equal(reply.status, 422);
    assert.equal((reply.body as { error: string }).error, "zoom_in_required");
    assert.equal(JSON.stringify(reply.body).includes("source_shards"), false);
  }
  assert.equal(calls[hanoi.dataset], 1);
});

test("truncation is partial and selects the nearest 24 shards", async () => {
  const many = manifest("hcmc-many", 106.68, 10.76, 30);
  const result = await body(req("many", many.bbox), deps([source("many", many.dataset)], { [many.dataset]: many }, true));
  assert.equal(result.coverage?.state, "partial");
  assert.equal(result.source_shards!["logical/many"].length, 24);
  assert.match(result.coverage!.reasons[0], /more than 24 shards/);
});

test("the whole-file byte budget gates a view that a range host allows", async () => {
  const large = manifest("hcmc-large", 106.68, 10.76, 4, 40_000_000);
  const q = req("large", large.bbox);
  const blocked = await handle("POST", "/api/query", q, deps([source("large", large.dataset)], { [large.dataset]: large }, false), newState());
  assert.equal(blocked.status, 422);
  assert.equal((blocked.body as { error: string }).error, "zoom_in_required");
  assert.match((blocked.body as { message: string }).message, /too much data/);
  const allowed = await body(q, deps([source("large", large.dataset)], { [large.dataset]: large }, true));
  assert.equal(allowed.coverage?.state, "complete");
});

test("an empty view binds the smallest probe shard and reports empty coverage", async () => {
  const result = await body(req("hn", [108, 15, 108.01, 15.01]), deps([source("hn", hanoi.dataset)], { [hanoi.dataset]: hanoi }, true));
  assert.equal(result.coverage?.state, "empty");
  assert.equal(result.coverage?.shards_selected, 0);
  assert.equal(result.source_shards!["logical/hn"].length, 1);
  assert.deepEqual(result.physical.partitions?.[0].selected_ids, []);
});

test("view_zoom is transport-only and shard ids and URLs never enter the plan", async () => {
  const s = source("hn", hanoi.dataset);
  assert.equal(planRequest(req("hn", hanoi.bbox), [s]).planJson, planRequest(req("hn", hanoi.bbox, { view_zoom: 20 }), [s]).planJson);
  const a = await body(req("hn", hanoi.bbox), deps([s], { [hanoi.dataset]: hanoi }, true));
  const b = await body(req("hn", hanoi.bbox, { view_zoom: 20 }), deps([s], { [hanoi.dataset]: hanoi }, true));
  assert.equal(a.plan_id, b.plan_id);
  const serialized = JSON.stringify(a.ir);
  for (const shard of hanoi.partitions) {
    assert.equal(serialized.includes(shard.id), false);
    assert.equal(serialized.includes(shard.url), false);
  }
});

test("a non-partitioned source keeps the legacy response unchanged", async () => {
  const legacy: StaticSource = {
    ...source("legacy", "unused", "logical/legacy"), partitioned: undefined, file: "legacy.parquet", size_bytes: 1000, rows: 10, row_groups: 1,
    row_group_stats: [{ index: 0, rows: 10, bytes: 1000, bbox: [106.68, 10.76, 106.70, 10.78] }],
  };
  const manifestRoot: DataManifest = { version: "v1", host: null, files: { legacy: { file: "legacy.parquet", path: "legacy.parquet", bytes: 1000, sha256: "x" } } };
  const baseline: GatewayDeps = { pack: { sources: [legacy], catalog: {}, manifest: manifestRoot }, fileUrl: () => "https://legacy.example/legacy.parquet" };
  const withCatalog: GatewayDeps = { ...baseline, partitions: catalog({ [hanoi.dataset]: hanoi }) };
  const q = req("legacy", [106.68, 10.76, 106.70, 10.78]);
  const first = await handle("POST", "/api/query", q, baseline, newState());
  const second = await handle("POST", "/api/query", q, withCatalog, newState());
  assert.deepEqual(second, first);
});

test("partitioned source metadata and row-group routes remain usable without a file", async () => {
  const d = deps([source("hn", hanoi.dataset)], { [hanoi.dataset]: hanoi }, true);
  const listed = await handle("GET", "/api/sources", undefined, d, newState());
  const meta = (listed.body as { sources: { id: string; file?: string }[] }).sources[0];
  assert.equal(meta.id, "hn");
  assert.equal("file" in meta, false);
  const groups = await handle("GET", "/api/sources/hn/row_groups", undefined, d, newState());
  assert.deepEqual((groups.body as { row_groups: unknown[] }).row_groups, []);
});
