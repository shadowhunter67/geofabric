import assert from "node:assert/strict";
import { mkdtemp, rm, writeFile, mkdir } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { startServer } from "../scripts/range-data-server.mjs";

let root: string;
let outside: string;
let base: string;
let instance: Awaited<ReturnType<typeof startServer>>;
const payload = Buffer.from("0123456789abcdefghijklmnopqrstuvwxyz");

before(async () => {
  root = await mkdtemp(join(tmpdir(), "gf-range-server-"));
  outside = `${root}-outside.txt`;
  await mkdir(join(root, "v2", "places"), { recursive: true });
  await writeFile(join(root, "v2", "places", "leaf.parquet.zip"), payload);
  await writeFile(join(root, "v2", "places", "partitions.json"), "{\"ok\":true}");
  await writeFile(outside, "outside");
  instance = await startServer({ dir: root, port: 0, cache: "no-store" });
  base = `http://127.0.0.1:${instance.port}`;
});

after(async () => {
  await instance.close();
  await rm(root, { recursive: true, force: true });
  await rm(outside, { force: true });
});

async function reset() {
  assert.equal((await fetch(`${base}/__gf/reset`, { method: "POST" })).status, 204);
}

function assertCors(response: Response) {
  assert.equal(response.headers.get("access-control-allow-origin"), "*");
  assert.equal(response.headers.get("access-control-allow-headers"), "Range, Content-Type, If-Range, If-None-Match");
  assert.equal(response.headers.get("access-control-allow-methods"), "GET, HEAD, OPTIONS");
  assert.equal(response.headers.get("access-control-expose-headers"), "Content-Length, Content-Range, Accept-Ranges, ETag");
  assert.equal(response.headers.get("access-control-max-age"), "600");
}

test("serves a whole file with CDN-like headers", async () => {
  await reset();
  const response = await fetch(`${base}/v2/places/leaf.parquet.zip`);
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("content-length"), String(payload.length));
  assert.equal(response.headers.get("accept-ranges"), "bytes");
  assert.equal(response.headers.get("content-encoding"), null);
  assert.equal(response.headers.get("content-type"), "application/octet-stream");
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.match(response.headers.get("etag") ?? "", /^\"[0-9a-f]+-[0-9a-f]+\"$/);
  assert.deepEqual(Buffer.from(await response.arrayBuffer()), payload);

  const json = await fetch(`${base}/v2/places/partitions.json`);
  assert.equal(json.headers.get("content-type"), "application/json");
});

test("supports single byte ranges and ranged HEAD", async () => {
  const cases = [
    ["bytes=0-9", 0, 9],
    ["bytes=10-", 10, payload.length - 1],
    ["bytes=-5", payload.length - 5, payload.length - 1],
    ["bytes=30-999", 30, payload.length - 1],
  ] as const;
  for (const [range, start, end] of cases) {
    const response = await fetch(`${base}/v2/places/leaf.parquet.zip`, { headers: { Range: range } });
    assert.equal(response.status, 206, range);
    assert.equal(response.headers.get("content-range"), `bytes ${start}-${end}/${payload.length}`);
    assert.equal(response.headers.get("content-length"), String(end - start + 1));
    assert.deepEqual(Buffer.from(await response.arrayBuffer()), payload.subarray(start, end + 1));
  }

  const head = await fetch(`${base}/v2/places/leaf.parquet.zip`, { method: "HEAD", headers: { Range: "bytes=1-3" } });
  assert.equal(head.status, 206);
  assert.equal(head.headers.get("content-range"), `bytes 1-3/${payload.length}`);
  assert.equal(head.headers.get("content-length"), "3");
  assert.equal((await head.arrayBuffer()).byteLength, 0);
});

test("returns 416 for invalid or unsatisfiable ranges and 200 for multi-range", async () => {
  for (const range of [`bytes=${payload.length}-`, "bytes=5-2"]) {
    const response = await fetch(`${base}/v2/places/leaf.parquet.zip`, { headers: { Range: range } });
    assert.equal(response.status, 416);
    assert.equal(response.headers.get("content-range"), `bytes */${payload.length}`);
  }
  const multi = await fetch(`${base}/v2/places/leaf.parquet.zip`, { headers: { Range: "bytes=0-1,4-5" } });
  assert.equal(multi.status, 200);
  assert.deepEqual(Buffer.from(await multi.arrayBuffer()), payload);
});

test("puts CORS headers on success, errors, and preflight", async () => {
  const responses = [
    await fetch(`${base}/v2/places/leaf.parquet.zip`),
    await fetch(`${base}/v2/places/leaf.parquet.zip`, { headers: { Range: "bytes=0-1" } }),
    await fetch(`${base}/missing`),
    await fetch(`${base}/v2/places/leaf.parquet.zip`, { headers: { Range: "bytes=999-" } }),
    await fetch(`${base}/v2/places/leaf.parquet.zip`, { method: "OPTIONS", headers: { "Access-Control-Request-Headers": "range" } }),
  ];
  assert.deepEqual(responses.map((response) => response.status), [200, 206, 404, 416, 204]);
  responses.forEach(assertCors);
});

test("rejects traversal and backslash path forms", async () => {
  const paths = [
    "/../x",
    "/%2e%2e/x",
    "/a/..%2f..%2fx",
    "/a%5c..%5c..%5cx",
    "/%5c%5cserver%5cshare",
    `/%2e%2e/${encodeURIComponent(outside.split(/[\\/]/).pop() ?? "outside")}`,
  ];
  for (const path of paths) {
    const response = await fetch(`${base}${path}`);
    assert.ok(response.status === 400 || response.status === 404, `${path}: ${response.status}`);
    assert.notEqual(await response.text(), "outside");
  }
});

test("records exact logs and aggregate statistics", async () => {
  await reset();
  await (await fetch(`${base}/v2/places/leaf.parquet.zip`)).arrayBuffer();
  await (await fetch(`${base}/v2/places/leaf.parquet.zip`, { headers: { Range: "bytes=0-4" } })).arrayBuffer();
  await fetch(`${base}/v2/places/partitions.json`, { method: "HEAD", headers: { Range: "bytes=0-2" } });
  await fetch(`${base}/missing`);

  const log = await (await fetch(`${base}/__gf/log`)).json();
  assert.equal(log.length, 4);
  assert.deepEqual(log.map((entry: { seq: number; status: number; bytes_sent: number; whole: boolean }) =>
    [entry.seq, entry.status, entry.bytes_sent, entry.whole]), [
    [1, 200, payload.length, true],
    [2, 206, 5, false],
    [3, 206, 0, false],
    [4, 404, 0, false],
  ]);
  assert.ok(log.every((entry: { ms: number }) => typeof entry.ms === "number" && entry.ms >= 0));
  assert.deepEqual((await (await fetch(`${base}/__gf/log?since=2`)).json()).map((entry: { seq: number }) => entry.seq), [3, 4]);

  const stats = await (await fetch(`${base}/__gf/stats`)).json();
  assert.deepEqual(stats, {
    requests: 4,
    by_status: { 200: 1, 206: 2, 404: 1 },
    range_requests: 2,
    whole_file_gets: 1,
    head_requests: 1,
    bytes_sent: payload.length + 5,
    by_dataset: {
      places: {
        requests: 3,
        range_requests: 2,
        whole_file_gets: 1,
        bytes_sent: payload.length + 5,
        files: 2,
        file_list: ["/v2/places/leaf.parquet.zip", "/v2/places/partitions.json"],
      },
    },
  });
  await reset();
  assert.deepEqual(await (await fetch(`${base}/__gf/log`)).json(), []);
  assert.equal((await (await fetch(`${base}/__gf/stats`)).json()).requests, 0);
});

test("supports both cache modes", async () => {
  const immutable = await startServer({ dir: root, port: 0, cache: "immutable" });
  try {
    const response = await fetch(`http://127.0.0.1:${immutable.port}/v2/places/leaf.parquet.zip`);
    assert.equal(response.headers.get("cache-control"), "public, max-age=31536000, immutable");
  } finally {
    await immutable.close();
  }
});

test("successive ranges reconstruct a multi-megabyte file", async () => {
  const large = Buffer.allocUnsafe(3 * 1024 * 1024 + 137);
  for (let index = 0; index < large.length; index += 1) large[index] = index % 251;
  await writeFile(join(root, "v2", "places", "large.parquet.zip"), large);
  const pieces: Buffer[] = [];
  const chunkSize = 512 * 1024;
  for (let start = 0; start < large.length; start += chunkSize) {
    const end = Math.min(start + chunkSize - 1, large.length - 1);
    const response = await fetch(`${base}/v2/places/large.parquet.zip`, { headers: { Range: `bytes=${start}-${end}` } });
    assert.equal(response.status, 206);
    pieces.push(Buffer.from(await response.arrayBuffer()));
  }
  assert.deepEqual(Buffer.concat(pieces), large);
});
