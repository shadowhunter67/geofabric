import { test } from "node:test";
import assert from "node:assert/strict";
import { EngineError } from "../src/engine/contract.ts";
import { LatestWins, applyIfCurrent, isAbortError } from "../src/latest-wins.ts";

test("a second start aborts and supersedes the first without old finish affecting the new run", () => {
  const latest = new LatestWins();
  const first = latest.start();
  const second = latest.start();
  assert.equal(first.signal.aborted, true);
  assert.equal(first.isCurrent(), false);
  assert.equal(second.signal.aborted, false);
  assert.equal(second.isCurrent(), true);
  first.finish();
  assert.equal(second.isCurrent(), true);
  assert.equal(latest.current(), second.id);
});

test("a slow stale result is discarded while the fast latest result is applied", async () => {
  const latest = new LatestWins();
  const applied: string[] = [];
  let releaseA!: () => void;
  const slow = new Promise<void>((resolve) => { releaseA = resolve; });
  const a = latest.start();
  const runA = slow.then(() => applyIfCurrent(a, () => applied.push("A")));
  const b = latest.start();
  applyIfCurrent(b, () => applied.push("B"));
  releaseA();
  await runA;
  assert.deepEqual(applied, ["B"]);
  assert.doesNotThrow(() => {
    try { throw a.signal.reason; }
    catch (error) { if (!isAbortError(error)) throw error; }
  }, "A's abort is classified and swallowed");
});

test("three rapid starts leave only the last handle current", () => {
  const latest = new LatestWins();
  const handles = [latest.start(), latest.start(), latest.start()];
  assert.deepEqual(handles.map((handle) => handle.isCurrent()), [false, false, true]);
  handles[2].finish();
  assert.equal(handles[2].isCurrent(), false);
});

test("abort error classification covers browser, engine, generic, and non-error values", () => {
  assert.equal(isAbortError(new DOMException("stopped", "AbortError")), true);
  assert.equal(isAbortError(new EngineError("cancelled", "query cancelled")), true);
  assert.equal(isAbortError(new Error("operation was aborted")), true);
  const named = new Error("stopped");
  named.name = "CancelledError";
  assert.equal(isAbortError(named), true);
  assert.equal(isAbortError(new Error("ordinary failure")), false);
  assert.equal(isAbortError("cancelled by caller"), true);
  assert.equal(isAbortError("ordinary failure"), false);
  assert.equal(isAbortError(undefined), false);
});

test("applyIfCurrent guards side effects", () => {
  let applied = 0;
  assert.equal(applyIfCurrent({ isCurrent: () => true }, () => ++applied), 1);
  assert.equal(applyIfCurrent({ isCurrent: () => false }, () => ++applied), undefined);
  assert.equal(applied, 1);
});
