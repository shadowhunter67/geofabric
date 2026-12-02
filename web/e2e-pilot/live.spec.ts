import { expect, test } from "@playwright/test";

// Smoke test of the DEPLOYED site (PUBLIC_URL=https://<owner>.github.io/geofabric/), not part of the local run:
// the country view draws the provinces, and a pilot city loads real buildings from the data host.
const URL_ = process.env.PUBLIC_URL;
test.skip(!URL_, "set PUBLIC_URL to the deployed site");

test("live site: provinces at country zoom, buildings in Da Nang, no console errors", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  const hosts = new Set<string>();
  page.on("request", (r) => hosts.add(new URL(r.url()).host));
  await page.goto(`${URL_!.replace(/\/?$/, "/")}?e2e=1&lang=en`);
  await page.waitForFunction(() => (window as any).__gf?.state.cur && !(window as any).__gf.state.busy && (window as any).__gf.state.settling === false, undefined, { timeout: 90_000 });
  await expect.poll(() => page.evaluate(() => (window as any).__gf.map.queryRenderedFeatures({ layers: ["overview-fill"] }).length), { timeout: 30_000 }).toBeGreaterThanOrEqual(34);
  await page.evaluate(() => (window as any).__gf.map.jumpTo({ center: [108.22, 16.065], zoom: 15.5 }));
  await expect.poll(() => page.evaluate(() => (window as any).__gf.state.last?.rows_total ?? 0), { timeout: 90_000 }).toBeGreaterThan(1000);
  const engine = await page.evaluate(() => (window as any).__gf.state.last.physical.engine);
  expect(engine).toBe("duckdb-wasm");
  expect([...hosts].some((h) => h === "gcore.jsdelivr.net")).toBe(true);
  expect(errors).toEqual([]);
});
