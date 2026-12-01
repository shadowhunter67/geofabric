import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";
import { mkdirSync, writeFileSync } from "node:fs";

// What the pilot costs on the wire (ADR-017): startup, a first look at a city, and the same look again. Numbers come from the data
// server's own request log; they are recorded in data/quality/pilot_v2/budget.json. Only invariants are asserted, not speed.
const DATA = "http://127.0.0.1:8890";
const report: Record<string, unknown> = {};

type Stats = { by_status: Record<string, number>; range_requests: number; whole_file_gets: number; head_requests: number; bytes_sent: number; by_dataset: Record<string, { requests: number; bytes_sent: number; files: number; file_list: string[] }> };

async function stats(page: Page): Promise<Stats> {
  await page.waitForTimeout(500); // the server logs a response when it has finished sending it
  return (await page.request.get(`${DATA}/__gf/stats`)).json();
}
const reset = (page: Page) => page.request.post(`${DATA}/__gf/reset`);

async function settled(page: Page) {
  // loading flags flip a moment after a camera move: require a quiet state twice, one second apart
  const quiet = () => page.waitForFunction(() => {
    const gf = (window as any).__gf;
    return gf && gf.state.cur && !gf.state.busy && gf.state.settling === false && Object.values(gf.contextInfo()).every((c: any) => !c.loading);
  }, undefined, { timeout: 90_000 });
  await quiet();
  await page.waitForTimeout(1500);
  await quiet();
}

async function look(page: Page, center: [number, number], zoom: number) {
  await page.evaluate(({ center, zoom }) => (window as any).__gf.map.jumpTo({ center, zoom }), { center, zoom });
  await settled(page);
}

const snapshot = (page: Page) => page.evaluate(() => {
  const gf = (window as any).__gf;
  return { status: document.querySelector('[data-testid="status"]')?.textContent ?? "", source: gf.state.cur.id, rows: gf.state.last?.rows_total ?? null, coverage: gf.state.last?.coverage?.state ?? null, zoom: gf.map.getZoom(), context: gf.contextInfo() };
});

// the basemap is cut off at name resolution: page.route would switch the HTTP cache off and falsify the repeat view
test.use({ launchOptions: { args: ["--host-resolver-rules=MAP tiles.openfreemap.org ~NOTFOUND"] } });

test.afterAll(() => {
  const out = new URL("../../data/quality/pilot_v2/", import.meta.url);
  mkdirSync(out, { recursive: true });
  writeFileSync(new URL(`budget${process.env.GF_CACHE === "immutable" ? "-immutable" : ""}${process.env.GF_TAG ? `-${process.env.GF_TAG}` : ""}.json`, out), JSON.stringify(report, null, 2) + "\n");
});

test("startup, first city view, repeat view, and the country view", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await reset(page);
  await page.goto("./?e2e=1&mode=developer&lang=en");
  await settled(page);
  const startup = await stats(page);
  report.startup = { ...startup, view: await snapshot(page) };
  // the country view draws the province outlines and credits them
  await expect.poll(() => page.evaluate(() => (window as any).__gf.map.queryRenderedFeatures({ layers: ["overview-fill"] }).length)).toBeGreaterThanOrEqual(34);
  await expect(page.locator(".map-attribution")).toContainText("Overture");
  expect(startup.by_dataset.overview?.bytes_sent ?? 0, "the outlines are a small file").toBeLessThan(1_500_000);
  await page.screenshot({ path: "test-results/pilot-startup.png" });
  expect(startup.by_dataset.overture_buildings?.file_list.filter((f) => f.endsWith(".parquet.zip")) ?? [], "the opening view opens no building shard").toEqual([]);

  const views: [string, [number, number], number][] = [["da_nang", [108.22, 16.065], 15.5], ["can_tho", [105.783, 10.035], 15.5]];
  for (const [name, center, zoom] of views) {
    await reset(page);
    await look(page, center, zoom);
    const first = await stats(page);
    report[`${name}_first`] = { ...first, view: await snapshot(page) };
    await page.screenshot({ path: `test-results/pilot-${name}.png` });
    // no click on "Run": the first city follows a gated country view, the second leaves the view that was asked for
    const shown = await snapshot(page);
    expect(shown.rows ?? 0, `buildings appear after moving to ${name}`).toBeGreaterThan(0);
    expect(first.by_dataset.overture_buildings?.bytes_sent ?? 0, `${name} was really queried`).toBeGreaterThan(100_000);
  }

  await reset(page);
  await look(page, views[0][1], 15.5);
  const again = await stats(page);
  report.first_city_repeat = { ...again, view: await snapshot(page) };

  await reset(page);
  await look(page, [106.5, 16.0], 5);
  report.country = { ...(await stats(page)), view: await snapshot(page) };
  await page.screenshot({ path: "test-results/pilot-country.png" });

  expect(errors).toEqual([]);
});
