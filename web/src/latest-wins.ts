import { EngineError } from "./engine/contract.ts";

export interface LatestHandle {
  id: number;
  signal: AbortSignal;
  isCurrent(): boolean;
  finish(): void;
}

function abortError(): Error {
  if (typeof DOMException !== "undefined") return new DOMException("Aborted", "AbortError");
  const error = new Error("Aborted");
  error.name = "AbortError";
  return error;
}

/** Coordinates asynchronous work so only the most recently started run may publish a result. */
export class LatestWins {
  private generation = 0;
  private active: { id: number; controller: AbortController; done: boolean } | null = null;

  start(): LatestHandle {
    if (this.active && !this.active.done) this.active.controller.abort(abortError());
    const run = { id: ++this.generation, controller: new AbortController(), done: false };
    this.active = run;
    return {
      id: run.id,
      signal: run.controller.signal,
      isCurrent: () => this.active === run && !run.done,
      finish: () => { run.done = true; },
    };
  }

  current(): number { return this.generation; }
}

export function isAbortError(error: unknown): boolean {
  if (error instanceof EngineError && error.kind === "cancelled") return true;
  if (error instanceof Error) return /abort(?:ed)?|cancel(?:led|ed)/i.test(`${error.name} ${error.message}`);
  return typeof error === "string" && /abort(?:ed)?|cancel(?:led|ed)/i.test(error);
}

/** Invoke `fn` only while `handle` is still the latest unfinished run. */
export function applyIfCurrent<T>(handle: Pick<LatestHandle, "isCurrent">, fn: () => T): T | undefined {
  return handle.isCurrent() ? fn() : undefined;
}
