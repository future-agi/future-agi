import { request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { fetchRoute } from '../../lib/backend-request';
import { flowAnnotation } from '../../lib/flow-meta';
import { PAGER_VIEWPORT, UI_READY, openObserveList, pagerButton, readPager, selectPageSize, waitForCurrentPage } from '../../lib/pager';
import { TRACE_LIST_PATH, isTraceListResponse, seedTraceProject, traceListParams } from '../../lib/trace-list-seed';
test.use({ viewport: PAGER_VIEWPORT }); // why this size: lib/pager.ts

// Split from list-pagination.spec.ts so boundary and page-size cases run on
// separate shards/workers; the seed and trace list request matchers are shared
// in lib/trace-list-seed.ts.

test('OBS-E2E-029: an exactly-full final page ends pagination without offering a phantom next page', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-029', area: 'observe',
    userGoal: 'A developer whose trace count divides evenly by the page size sees a real last page, not an empty page N+1',
    steps: ['seed 30 traces (exactly 3 full pages of 10) into one project over OTLP',
            "open the project's trace list at page size 10",
            'walk forward to the third page',
            'confirm no fourth page is offered, Next is disabled, and the grid is not empty'],
    backendChecks: ['all 30 seeded trace_ids present in CH `spans` (FINAL) under the auto-created project'],
  }),
}, async ({ page, actor, probe }) => {
  test.setTimeout(180_000);
  const req = await request.newContext();
  const TOTAL = 30;
  const SIZE = 10;
  const projectId = await seedTraceProject(req, probe, actor, TOTAL, 'edg01');
  const traceNames = page.locator('.clean-data-table:visible .ag-row [col-id="trace_name"]');

  await openObserveList(page, `/dashboard/observe/${projectId}/llm-tracing?tab=traces&selectedTab=trace`);
  await expect(traceNames).toHaveCount(25, { timeout: UI_READY });

  const resized = page.waitForResponse(
    (r) => isTraceListResponse(r, { project_id: projectId, page_size: SIZE }),
    { timeout: UI_READY });
  await selectPageSize(page, String(SIZE));
  await resized;
  await expect(traceNames).toHaveCount(SIZE, { timeout: UI_READY });
  await waitForCurrentPage(page, 1);

  for (const target of [2, 3]) {
    // eslint-disable-next-line no-await-in-loop
    await test.step(`walk to page ${target}`, async () => {
      const advanced = page.waitForResponse(
        (r) => isTraceListResponse(r, { project_id: projectId }),
        { timeout: UI_READY });
      await pagerButton(page, 'Next page').click();
      await advanced;
      await waitForCurrentPage(page, target);
    });
  }

  const pager = await readPager(page);
  // EDG-01: page 3 (30 / 10) is terminal — no page 4 is ever offered, Next is
  // disabled, and the last page is a real full page, not an empty one.
  expect(pager.numbers).not.toContain(4);
  expect(pager.nextDisabled).toBe(true);
  expect(pager.trailingEllipsis).toBe(false);
  await expect(traceNames).toHaveCount(SIZE, { timeout: UI_READY });
  await expect(traceNames.first()).toBeVisible();

  await req.dispose();
});

test('OBS-E2E-030: has_more without a strictly greater total promises no page number, but keeps Next enabled', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-030', area: 'observe',
    userGoal: 'A developer searching a sparse cursor window is never shown a page number the transport cannot prove exists',
    steps: ['seed 25 traces into one project over OTLP',
            "open the project's trace list at page size 10",
            'intercept the page-2 response to report has_more=true with a total equal to the rows already seen',
            'walk to page 2',
            'confirm no cur+1 page number is offered, while Next stays enabled'],
    backendChecks: ['all 25 seeded trace_ids present in CH `spans` (FINAL) under the auto-created project'],
  }),
}, async ({ page, actor, probe }) => {
  test.setTimeout(180_000);
  const req = await request.newContext();
  const TOTAL = 25;
  const SIZE = 10;
  const projectId = await seedTraceProject(req, probe, actor, TOTAL, 'neg01');
  const traceNames = page.locator('.clean-data-table:visible .ag-row [col-id="trace_name"]');

  await openObserveList(page, `/dashboard/observe/${projectId}/llm-tracing?tab=traces&selectedTab=trace`);
  await expect(traceNames).toHaveCount(25, { timeout: UI_READY });

  const resized = page.waitForResponse(
    (r) => isTraceListResponse(r, { project_id: projectId, page_size: SIZE }),
    { timeout: UI_READY });
  await selectPageSize(page, String(SIZE));
  await resized;
  await expect(traceNames).toHaveCount(SIZE, { timeout: UI_READY });
  await waitForCurrentPage(page, 1);

  // Rewrite exactly one response: keep `has_more: true` (there IS more window
  // to search) but set the reported total equal to the rows the UI will have
  // seen after this page (`seen`), not strictly greater than it — the one
  // condition under which `getListPagerState` must not promise a page number
  // for it (list_cursor.py:518-520; see the `provenNext` comment in
  // `listPagerState.js`). This state is not reachable by seeding real rows —
  // it depends on the exact relationship between a lower-bound total and the
  // cursor search window, an internal transport detail — so it is produced by
  // intercepting one real response and adjusting only its metadata, not its
  // rows.
  let rewritten = false;
  await page.route(
    (url) => url.pathname === TRACE_LIST_PATH,
    async (route) => {
      if (rewritten || route.request().method() !== 'POST'
        || traceListParams(route.request()).project_id !== projectId) {
        await route.continue(); return;
      }
      rewritten = true;
      const response = await fetchRoute(route);
      const body = await response.json();
      const seen = SIZE * 2; // page 1 (10 rows) + this page (10 rows)
      body.result.metadata.has_more = true;
      body.result.metadata.total_rows = seen;
      body.result.metadata.total_rows_is_lower_bound = false;
      await route.fulfill({ response, json: body });
    },
  );

  const advanced = page.waitForResponse(
    (r) => isTraceListResponse(r, { project_id: projectId }),
    { timeout: UI_READY });
  await pagerButton(page, 'Next page').click();
  await advanced;
  await waitForCurrentPage(page, 2);

  const pager = await readPager(page);
  // NEG-01: no page 3 button — the reported total does not strictly exceed
  // what's already been seen, so a further page is searchable but not proven.
  expect(pager.numbers).toEqual([1, 2]);
  expect(pager.numbers).not.toContain(3);
  // Next stays enabled: has_more says there is more window left to search,
  // even though no page number can honestly be drawn for it yet.
  expect(pager.nextDisabled).toBe(false);

  await req.dispose();
});

test('OBS-E2E-033: changing page size changes the outbound page_size, the rendered row count, and resets to page 1', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-033', area: 'observe',
    userGoal: 'A developer who changes results-per-page gets exactly that many rows and starts back at page 1, not a stale mid-list position',
    steps: ['seed 60 traces into one project over OTLP',
            "open the project's trace list at the default page size",
            'change the page size control to 10',
            'confirm the outbound request carries page_size=10, the grid renders 10 rows, and the pager is back on page 1'],
    backendChecks: ['all 60 seeded trace_ids present in CH `spans` (FINAL) under the auto-created project'],
  }),
}, async ({ page, actor, probe }) => {
  test.setTimeout(180_000);
  const req = await request.newContext();
  const TOTAL = 60;
  const NEW_SIZE = 10;
  const projectId = await seedTraceProject(req, probe, actor, TOTAL, 'pag04');
  const traceNames = page.locator('.clean-data-table:visible .ag-row [col-id="trace_name"]');

  await openObserveList(page, `/dashboard/observe/${projectId}/llm-tracing?tab=traces&selectedTab=trace`);
  await expect(traceNames).toHaveCount(25, { timeout: UI_READY });

  const resized = page.waitForResponse(
    (r) => isTraceListResponse(r, { project_id: projectId, page_size: NEW_SIZE }),
    { timeout: UI_READY });
  await selectPageSize(page, String(NEW_SIZE));
  const response = await resized;

  // PAG-04: the request itself, not just the UI, carries the new page size.
  expect(traceListParams(response.request()).page_size).toBe(NEW_SIZE);

  await expect(traceNames).toHaveCount(NEW_SIZE, { timeout: UI_READY });
  await waitForCurrentPage(page, 1);
  const pager = await readPager(page);
  expect(pager.current).toBe(1);
  expect(pager.prevDisabled).toBe(true);

  await req.dispose();
});
