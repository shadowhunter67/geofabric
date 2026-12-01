import { defineConfig } from "@playwright/test";

// Vietnam pilot, end to end: the static bundle with the PARTITIONED pilot pack, the shards served by a local Range server.
// Needs the local pilot data (data/pilot/stage, git-ignored), so it is not part of CI.
//   cd web && npm run lowering && npx vite build --mode static --base /geofabric/ --outDir dist-pilot
//   GF_OUT=dist-pilot GF_DEMO_DIR=data/public-demo-pilot node scripts/copy-demo.mjs
//   npx playwright test -c playwright.pilot.config.ts
// GF_STAGE=<dir> serves another staged build (with the matching pack in GF_DEMO_DIR); GF_TAG suffixes the budget file.
// GF_CACHE=immutable serves the shards with a one-year cache header (what a commit-pinned CDN sends); budget-immutable.json.
const APP_PORT = 4181;
const DATA_PORT = 8890; // fixed: the local pilot pack names http://127.0.0.1:8890/ as its data host
const BASE = `http://127.0.0.1:${APP_PORT}/geofabric/`;

export default defineConfig({
  testDir: "./e2e-pilot",
  timeout: 120_000,
  workers: 1,
  retries: 0,
  reporter: [["list"]],
  use: { baseURL: BASE, channel: (process.env.PW_CHANNEL ?? "chrome") as "chrome" | "msedge", headless: true, viewport: { width: 1500, height: 900 } },
  // never reuse a server already on the port: a stale one would silently serve every test
  webServer: [
    { command: `node scripts/range-data-server.mjs ${process.env.GF_STAGE ?? "../data/pilot/stage"} ${DATA_PORT} --cache ${process.env.GF_CACHE ?? "no-store"}`, port: DATA_PORT, reuseExistingServer: false, timeout: 30_000 },
    { command: `node scripts/pages-like-server.mjs dist-pilot ${APP_PORT}`, url: BASE, reuseExistingServer: false, timeout: 60_000 },
  ],
});
