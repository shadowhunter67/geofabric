import http from "node:http";
import { createReadStream } from "node:fs";
import { realpath, stat } from "node:fs/promises";
import { extname, relative, resolve, sep } from "node:path";
import { pathToFileURL } from "node:url";

const CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "Range, Content-Type, If-Range, If-None-Match",
  "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
  "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges, ETag",
  "Access-Control-Max-Age": "600",
};

const CACHE_HEADERS = {
  "no-store": "no-store",
  immutable: "public, max-age=31536000, immutable",
};

function send(res, status, headers = {}, body = undefined) {
  const bytes = body === undefined ? Buffer.alloc(0) : Buffer.from(body);
  res.writeHead(status, { ...CORS_HEADERS, "Content-Length": String(bytes.length), ...headers });
  res.end(bytes);
}

function safeRequestPath(requestTarget, root) {
  const rawPath = requestTarget.split(/[?#]/, 1)[0];
  let decoded;
  try {
    decoded = decodeURIComponent(rawPath);
  } catch {
    return null;
  }

  if (
    !decoded.startsWith("/") ||
    decoded.startsWith("//") ||
    decoded.includes("\\") ||
    decoded.includes("\0")
  ) return null;

  const segments = decoded.split("/");
  if (segments.some((segment) => segment === ".." || segment === "." || /^[A-Za-z]:/.test(segment))) return null;

  const candidate = resolve(root, `.${decoded}`);
  const fromRoot = relative(root, candidate);
  if (fromRoot === ".." || fromRoot.startsWith(`..${sep}`) || resolve(candidate) === resolve(root)) return null;
  return { decoded, candidate };
}

function parseRange(value, size) {
  if (!value) return { kind: "whole" };
  if (value.includes(",")) return { kind: "whole" };

  const match = /^bytes=(\d*)-(\d*)$/.exec(value);
  if (!match || (match[1] === "" && match[2] === "")) return { kind: "unsatisfiable" };

  let start;
  let end;
  if (match[1] === "") {
    const suffixLength = Number(match[2]);
    if (!Number.isSafeInteger(suffixLength) || suffixLength <= 0 || size === 0) return { kind: "unsatisfiable" };
    start = Math.max(0, size - suffixLength);
    end = size - 1;
  } else {
    start = Number(match[1]);
    end = match[2] === "" ? size - 1 : Number(match[2]);
    if (
      !Number.isSafeInteger(start) ||
      !Number.isSafeInteger(end) ||
      start >= size ||
      end < start
    ) return { kind: "unsatisfiable" };
    end = Math.min(end, size - 1);
  }
  return { kind: "range", start, end };
}

function statsFor(log) {
  const stats = {
    requests: log.length,
    by_status: {},
    range_requests: 0,
    whole_file_gets: 0,
    head_requests: 0,
    bytes_sent: 0,
    by_dataset: {},
  };

  for (const entry of log) {
    const status = String(entry.status);
    stats.by_status[status] = (stats.by_status[status] ?? 0) + 1;
    if (entry.status === 206) stats.range_requests += 1;
    if (entry.whole) stats.whole_file_gets += 1;
    if (entry.method === "HEAD") stats.head_requests += 1;
    stats.bytes_sent += entry.bytes_sent;

    const parts = entry.path.split("/").filter(Boolean);
    if (parts.length < 3) continue;
    const dataset = parts[1];
    const datasetStats = stats.by_dataset[dataset] ??= {
      requests: 0,
      range_requests: 0,
      whole_file_gets: 0,
      bytes_sent: 0,
      files: 0,
      file_list: [],
    };
    datasetStats.requests += 1;
    if (entry.status === 206) datasetStats.range_requests += 1;
    if (entry.whole) datasetStats.whole_file_gets += 1;
    datasetStats.bytes_sent += entry.bytes_sent;
    if (!datasetStats.file_list.includes(entry.path)) {
      datasetStats.file_list.push(entry.path);
      datasetStats.file_list.sort();
      datasetStats.files = datasetStats.file_list.length;
    }
  }
  return stats;
}

export async function startServer({ dir, port, cache = "no-store" }) {
  if (!(cache in CACHE_HEADERS)) throw new Error(`invalid cache mode: ${cache}`);
  if (!Number.isInteger(port) || port < 0 || port > 65535) throw new Error(`invalid port: ${port}`);
  const root = await realpath(resolve(dir));
  const log = [];
  let nextSeq = 1;

  const server = http.createServer(async (req, res) => {
    const started = performance.now();
    const method = req.method ?? "GET";
    const requestTarget = req.url ?? "/";
    const rawPath = requestTarget.split(/[?#]/, 1)[0];

    try {
      if (rawPath.startsWith("/__gf/")) {
        const url = new URL(requestTarget, "http://127.0.0.1");
        if (method === "OPTIONS") return send(res, 204);
        if (method === "GET" && url.pathname === "/__gf/log") {
          const sinceText = url.searchParams.get("since");
          const since = sinceText === null ? 0 : Number(sinceText);
          const body = JSON.stringify(log.filter((entry) => !Number.isFinite(since) || entry.seq > since));
          return send(res, 200, { "Content-Type": "application/json" }, body);
        }
        if (method === "GET" && url.pathname === "/__gf/stats") {
          return send(res, 200, { "Content-Type": "application/json" }, JSON.stringify(statsFor(log)));
        }
        if (method === "POST" && url.pathname === "/__gf/reset") {
          log.length = 0;
          nextSeq = 1;
          return send(res, 204);
        }
        return send(res, 404);
      }

      const rangeHeader = typeof req.headers.range === "string" ? req.headers.range : null;
      const record = (status, bytesSent, whole = false, path = rawPath) => {
        log.push({
          seq: nextSeq++, method, path, range: rangeHeader, status,
          bytes_sent: bytesSent, whole, ms: Math.max(0, performance.now() - started),
        });
      };

      if (method === "OPTIONS") {
        send(res, 204);
        record(204, 0);
        return;
      }
      if (method !== "GET" && method !== "HEAD") {
        send(res, 405, { Allow: "GET, HEAD, OPTIONS" });
        record(405, 0);
        return;
      }

      const safePath = safeRequestPath(requestTarget, root);
      if (!safePath) {
        send(res, 400);
        record(400, 0);
        return;
      }

      let filePath;
      let fileStat;
      try {
        filePath = await realpath(safePath.candidate);
        const fromRoot = relative(root, filePath);
        if (fromRoot === ".." || fromRoot.startsWith(`..${sep}`)) throw new Error("outside root");
        fileStat = await stat(filePath);
        if (!fileStat.isFile()) throw new Error("not a file");
      } catch {
        send(res, 404);
        record(404, 0, false, safePath.decoded);
        return;
      }

      const size = fileStat.size;
      const fileHeaders = {
        "Accept-Ranges": "bytes",
        "Cache-Control": CACHE_HEADERS[cache],
        ETag: `\"${size.toString(16)}-${Math.trunc(fileStat.mtimeMs).toString(16)}\"`,
        "Content-Type": extname(filePath).toLowerCase() === ".json" ? "application/json" : "application/octet-stream",
      };
      const parsedRange = parseRange(rangeHeader, size);
      if (parsedRange.kind === "unsatisfiable") {
        send(res, 416, { ...fileHeaders, "Content-Range": `bytes */${size}` });
        record(416, 0, false, safePath.decoded);
        return;
      }

      const ranged = parsedRange.kind === "range";
      const start = ranged ? parsedRange.start : 0;
      const end = ranged ? parsedRange.end : size - 1;
      const contentLength = ranged ? end - start + 1 : size;
      const status = ranged ? 206 : 200;
      const responseHeaders = {
        ...CORS_HEADERS,
        ...fileHeaders,
        "Content-Length": String(contentLength),
        ...(ranged ? { "Content-Range": `bytes ${start}-${end}/${size}` } : {}),
      };
      res.writeHead(status, responseHeaders);

      if (method === "HEAD" || contentLength === 0) {
        res.end();
        record(status, 0, false, safePath.decoded);
        return;
      }

      const stream = createReadStream(filePath, ranged ? { start, end } : undefined);
      stream.once("error", () => res.destroy());
      stream.pipe(res);
      res.once("finish", () => record(status, contentLength, status === 200 && rangeHeader === null, safePath.decoded));
    } catch {
      if (!res.headersSent) send(res, 500);
      else res.destroy();
    }
  });

  await new Promise((resolveListen, rejectListen) => {
    server.once("error", rejectListen);
    server.listen(port, "127.0.0.1", () => {
      server.off("error", rejectListen);
      resolveListen();
    });
  });
  const address = server.address();
  const actualPort = typeof address === "object" && address ? address.port : port;
  return {
    server,
    port: actualPort,
    close: () => new Promise((resolveClose, rejectClose) => {
      server.close((error) => error ? rejectClose(error) : resolveClose());
      server.closeAllConnections();
    }),
  };
}

async function main() {
  const args = process.argv.slice(2);
  const dir = args[0];
  const port = Number(args[1]);
  const cacheIndex = args.indexOf("--cache");
  const cache = cacheIndex === -1 ? "no-store" : args[cacheIndex + 1];
  if (!dir || !Number.isInteger(port) || (cacheIndex !== -1 && cacheIndex !== 2) || !(cache in CACHE_HEADERS)) {
    console.error("usage: node range-data-server.mjs <dir> <port> [--cache no-store|immutable]");
    process.exitCode = 1;
    return;
  }
  const instance = await startServer({ dir, port, cache });
  console.log(`range-data-server listening on http://127.0.0.1:${instance.port}/ (dir=${resolve(dir)}, cache=${cache})`);
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  await main();
}
