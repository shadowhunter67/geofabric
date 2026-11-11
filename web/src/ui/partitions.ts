import type { Physical } from "../types.ts";

type Partition = NonNullable<Physical["partitions"]>[number];

function partitionState(partition: Partition, total?: number): string {
  if (partition.state === "truncated") return "partial";
  if (partition.state === "empty" || partition.state === "gated") return partition.state;
  if (total != null && partition.selected_ids.length < total) return "partial";
  return "ok";
}

export function describePartitions(partition: Partition, opts: { total?: number }): { text: string; state: string } {
  const count = partition.selected_ids.length;
  const state = partitionState(partition, opts.total);
  const shards = count === 1 ? "shard" : "shards";
  const megabytes = (partition.estimated_bytes / 1_000_000).toFixed(1);
  return { text: `${partition.dataset}: ${count} ${shards}, ${megabytes} MB (${state})`, state };
}

export function formatShardIds(ids: string[], max = 6): string {
  const shown = ids.slice(0, Math.max(0, max));
  const rest = ids.length - shown.length;
  return `${shown.join(", ")}${rest > 0 ? `${shown.length ? " " : ""}+${rest} more` : ""}`;
}
