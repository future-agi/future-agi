import { request } from '@playwright/test';
import type { Route } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { sendTrace } from '../../lib/otlp';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// frontend/src/utils/axios.js endpoints.project.getSpansForObserveProject; SpanGrid.jsx
// loadSpanObservePage sends it with readQuery, a POST with a JSON body.
const SPAN_LIST_PATH = '/tracer/observation-span/list_spans_observe/';
// ObserveHeader.jsx: the "Auto refresh (10s)" interval.
const TICK = 10_000;
// How far past each tick the page's clock stops. A 503 is recorded here, so it has to stay
// inside LIST_AUTO_REFRESH_BACKOFF_SLACK_MS (1 s) of listAutoRefreshBackoff.js.
const AFTER_TICK = 500;
// Real time given to a request that must not happen; the page's clock stands still meanwhile.
const QUIET_SETTLE = 500;
// The body GeneralMethods.custom_error_response gives observation_span.py _span_list_503.
const UNAVAILABLE = 'Span data is temporarily unavailable. Please retry.';
const UNAVAILABLE_BODY = {
  status: false, type: 'service_unavailable', code: 'service_unavailable',
  detail: UNAVAILABLE, message: UNAVAILABLE, error: UNAVAILABLE, result: UNAVAILABLE,
};
const UI_READY = 60_000;

test.use({ viewport: { width: 1440, height: 900 } });

test('OBS-E2E-083: span list auto refresh waits 20 s then 40 s while the list answers 503, and Reload reads at once', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-083', area: 'observe',
    userGoal: 'A developer watching spans with auto refresh on sees automatic reads slow down while the list is unavailable, and gets the spans back at once with Reload',
    steps: [
      'ingest one trace, sign in through the page and open its project from Tracing',
      'switch the list to Spans and turn on Auto refresh (10s)',
      'let the span list answer 503 to four automatic reads in a row',
      'ingest a second trace meanwhile',
      'press Reload data as soon as the list answers again',
    ],
    backendChecks: [
      'the two spans of each trace are in CH spans (FINAL) for the project ahead of the list read',
      'the read after Reload is answered 200 by the backend',
    ],
    browserChecks: [
      'automatic reads go out at 10, 20, 40 and 80 seconds, and at no other 10-second tick',
      'each 503 shows "Couldn\'t load spans"',
      'Reload sends a read ahead of the next tick and shows the spans of both traces',
      'after that read the next 10-second tick reads the list again',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Two SPAN_VISIBLE 30 + sign-in 2 UI_READY 120 + open the list 2 UI_READY 120 + auto refresh on
  // UI_READY 60 + the 503 run 3 UI_READY 180 + recovery 2 UI_READY 120 + seeding headroom 30.
  test.setTimeout(660_000);
  page.setDefaultTimeout(UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-obs83-${suffix}`;
  const firstNames = [`obs83-1-child-${suffix}`, `obs83-1-root-${suffix}`];
  const secondNames = [`obs83-2-child-${suffix}`, `obs83-2-root-${suffix}`];
  const allNames = [...firstNames, ...secondNames].sort();
  // Both traces carry the same start, so the list's date range holds the second as well as the first.
  const startTimeUnixNano = BigInt(Date.now()) * 1_000_000n;
  const seedTrace = async ([childName, rootName]: string[]) => {
    const req = await request.newContext();
    try {
      await sendTrace(req, {
        collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey, projectName,
        childName, rootName, startTimeUnixNano, resourceAttributes: { project_type: 'observe' },
      });
    } finally {
      await req.dispose();
    }
  };
  const expectStored = (id: string, names: string[]) => expect.poll(async () => {
    const stored = await probe.ch<{ name: string }>(
      'SELECT name FROM spans FINAL WHERE project_id = {p:UUID}', { p: id });
    return stored.map(row => row.name).sort();
  }, POLL.SPAN_VISIBLE).toEqual([...names].sort());

  const projectId = await test.step('seed the first trace', async () => {
    await seedTrace(firstNames);
    const projects = await probe.pg<{ id: string }>(
      'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2',
      [projectName, actor.organizationId]);
    expect(projects).toHaveLength(1);
    await expectStored(projects[0].id, firstNames);
    return projects[0].id;
  });
  await testInfo.attach('seeded-spans', {
    body: JSON.stringify({ projectId, projectName, allNames }), contentType: 'application/json',
  });

  const cells = page.locator('.clean-data-table:visible .ag-row [col-id="span_name"]');
  const rowNames = async () => (await cells.allTextContents()).map(name => name.trim()).sort();
  const failure = page.getByRole('alert').filter({ hasText: "Couldn't load spans" });

  // While `unavailable`, this project's span list reads wait here to be answered with a 503.
  let unavailable = false;
  let reads = 0;
  const held: Route[] = [];
  // journey: the stack cannot be made to answer this list 503 on demand; every other read reaches the backend
  await page.route(url => url.pathname === SPAN_LIST_PATH, async route => {
    const sent = route.request();
    if (sent.method() !== 'POST' || sent.postDataJSON()?.project_id !== projectId) return route.continue();
    reads += 1;
    if (!unavailable) return route.continue();
    held.push(route);
  });
  // Ahead of the first load, so the app's Date.now() and timers are the page clock's. It runs at
  // real speed until pauseAt().
  await page.clock.install();

  await test.step('UI: sign in', () => signInThroughPage(page, actor), { timeout: 2 * UI_READY });

  await test.step('UI: open the project\'s Spans list', async () => {
    await page.getByRole('link', { name: 'Tracing', exact: true }).click();
    await page.getByPlaceholder('Search').fill(projectName);
    await page.getByText(projectName, { exact: true }).first().click();
    // ObserveToolbar.jsx: the Trace / Spans toggle.
    await page.getByRole('group', { name: 'Group traces by' })
      .getByRole('button', { name: 'Spans', exact: true }).click();
    await expect.poll(rowNames, { timeout: UI_READY }).toEqual([...firstNames].sort());
  }, { timeout: 2 * UI_READY });

  await test.step('UI: turn on auto refresh', async () => {
    // From here the page's time moves only with runFor(), so a tick is never early or late.
    await page.clock.pauseAt(Date.now() + 2_000);
    unavailable = true;
    // The switch's accessible name is its tooltip, so find it by its text.
    const autoRefresh = page.getByRole('switch').filter({ hasText: 'Auto refresh (10s)' });
    await autoRefresh.click();
    await expect(autoRefresh).toHaveAttribute('aria-checked', 'true', { timeout: UI_READY });
    await page.clock.runFor(AFTER_TICK);
    expect(held).toHaveLength(0);
    reads = 0;
  }, { timeout: UI_READY });

  const tickReads = async (second: number) => {
    await page.clock.runFor(TICK);
    await expect.poll(() => held.length, { message: `one read at ${second} s`, timeout: UI_READY }).toBe(1);
    // The new read clears the error on screen, so the alert below belongs to this 503.
    await expect(failure).toHaveCount(0, { timeout: UI_READY });
    await held.shift()!.fulfill({ status: 503, json: UNAVAILABLE_BODY });
    await expect(failure).toBeVisible({ timeout: UI_READY });
  };
  const tickPasses = async (second: number) => {
    await page.clock.runFor(TICK);
    await page.waitForTimeout(QUIET_SETTLE);
    expect(held, `no read at ${second} s`).toHaveLength(0);
    await expect(failure).toBeVisible();
  };

  await test.step('UI: automatic reads back off to 20 s, then 40 s', async () => {
    // One 503 keeps the 10 s cadence.
    await tickReads(10);
    // The second in a row waits 20 s.
    await tickReads(20);
    await tickPasses(30);
    // The third waits 40 s.
    await tickReads(40);
    for (const second of [50, 60, 70]) await tickPasses(second);
    // The fourth waits 80 s, which Reload must not wait for.
    await tickReads(80);
    expect(reads).toBe(4);
    await testInfo.attach('unavailable', { body: await page.screenshot(), contentType: 'image/png' });
  }, { timeout: 3 * UI_READY });

  await test.step('ingest a second trace while the list is unavailable', async () => {
    await seedTrace(secondNames);
    await expectStored(projectId, allNames);
  });

  await test.step('UI: Reload reads at once and restores the 10 s cadence', async () => {
    unavailable = false;
    const answered = page.waitForResponse(res => new URL(res.url()).pathname === SPAN_LIST_PATH
      && res.request().method() === 'POST', { timeout: UI_READY });
    // ObserveHeader.jsx reloadLabel: "Reload rows (…)" while the charts are still refreshing.
    await page.getByRole('button', { name: /^Reload (data|rows)/ }).click();
    // Lets the grid's zero-delay timers run; the next tick is still 9 s away.
    await page.clock.runFor(AFTER_TICK);
    expect((await answered).status()).toBe(200);
    // The grid paints on animation frames, which need the page's clock. At one try a second this
    // moves it by at most 6 s, so the next tick stays ahead. The second trace is on screen only
    // once this read is over, and a tick during a read would be skipped.
    await expect(async () => {
      await page.clock.runFor(100);
      expect(await rowNames()).toEqual(allNames);
    }).toPass({ timeout: UI_READY, intervals: [1_000] });
    await expect(failure).toHaveCount(0);
    expect(reads).toBe(5);

    // Without the reset the next automatic read would be more than a minute away.
    await page.clock.runFor(TICK);
    await expect.poll(() => reads, { message: 'one read at the next tick', timeout: UI_READY }).toBe(6);
  }, { timeout: 2 * UI_READY });
});
