import assert from "node:assert/strict";
import { test } from "node:test";
import { describePartitions, formatShardIds } from "../src/ui/partitions.ts";
import type { Physical } from "../src/types.ts";

type Partition = NonNullable<Physical["partitions"]>[number];

const partition = (changes: Partial<Partition> = {}): Partition => ({
  dataset: "overture_buildings",
  zoom: 12,
  extent: [105, 10, 106, 11],
  selected_ids: ["q0", "q1", "q2"],
  estimated_bytes: 14_600_000,
  state: "ok",
  ...changes,
});

test("describePartitions formats shard count, decimal MB and ok state", () => {
  assert.deepEqual(describePartitions(partition(), {}), {
    text: "overture_buildings: 3 shards, 14.6 MB (ok)",
    state: "ok",
  });
});

test("describePartitions uses singular shard and maps truncated to partial", () => {
  assert.deepEqual(describePartitions(partition({ selected_ids: ["q0"], estimated_bytes: 1_000_000, state: "truncated" }), {}), {
    text: "overture_buildings: 1 shard, 1.0 MB (partial)",
    state: "partial",
  });
});

test("describePartitions reports empty and gated states", () => {
  for (const state of ["empty", "gated"] as const) {
    const result = describePartitions(partition({ selected_ids: [], estimated_bytes: 0, state }), {});
    assert.equal(result.text, `overture_buildings: 0 shards, 0.0 MB (${state})`);
    assert.equal(result.state, state);
  }
});

test("describePartitions uses a supplied total to identify partial coverage", () => {
  assert.equal(describePartitions(partition(), { total: 4 }).state, "partial");
  assert.match(describePartitions(partition(), { total: 4 }).text, /\(partial\)$/);
});

test("formatShardIds keeps short lists and abbreviates long lists", () => {
  assert.equal(formatShardIds([]), "");
  assert.equal(formatShardIds(["q0", "q1"]), "q0, q1");
  assert.equal(formatShardIds(["q0", "q1", "q2", "q3"], 2), "q0, q1 +2 more");
  assert.equal(formatShardIds(["q0", "q1"], 0), "+2 more");
});
