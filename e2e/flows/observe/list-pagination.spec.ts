import { request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { fetchRoute } from '../../lib/backend-request';
import { flowAnnotation } from '../../lib/flow-meta';
import { PAGER_VIEWPORT, UI_READY, openObserveList, pagerButton, readPager, selectPageSize, waitForCurrentPage } from '../../lib/pager';
import { TRACE_LIST_PATH, isTraceListResponse, seedTraceProject, traceListParams } from '../../lib/trace-list-seed';
test.use({ viewport: PAGER_VIEWPORT }); // why this size: lib/pager.ts

// Split from list-pagination-interaction.spec.ts so the two halves can run on
// different shards; the seed and the trace list request matchers are shared in
// lib/trace-list-seed.ts.

const PAGE_SIZE = 10;
// 4 full pages of PAGE_SIZE plus a 5-row remainder page, so the walk crosses
// the point where the pager's window first opens a leading gap (page 4, by
// `windowedPageNumbers` in CursorGridPagination.jsx) and ends on a genuine
// partial last page.
const TOTAL_TRACES = 45;
const LAST_PAGE = 5;
const LAST_PAGE_ROWS = TOTAL_TRACES - PAGE_SIZE * (LAST_PAGE - 1);

// Pinned off the running app (2026-09-07 capture against Sessions, 136 rows at
// page size 25, walked to its true last page): the window is `{1} ∪
// {current-1..current+1 or current+proven-next}`, at most four numbers during
// a forward walk (a fifth, right-hand boundary number is drawn only once a
// walk returns to an earlier page than the furthest one reached — not
// exercised by this forward-only walk, see OBS-E2E-036), always including
// page 1; a leading gap opens once the window first leaves page 1's
// neighbourhood; the trailing ellipsis and Next both disappear only on the
// true last page. With 45 rows at page size 10 that walk is 5 pages long and
// the gap opens on page 4.
const EXPECTED_WINDOWS: Array<{
  page: number; numbers: number[]; leading: boolean; trailing: boolean;
  prevDisabled: boolean; nextDisabled: boolean; rows: number;
}> = [
  { page: 1, numbers: [1, 2], leading: false, trailing: true, prevDisabled: true, nextDisabled: false, rows: PAGE_SIZE },
  { page: 2, numbers: [1, 2, 3], leading: false, trailing: true, prevDisabled: false, nextDisabled: false, rows: PAGE_SIZE },
  { page: 3, numbers: [1, 2, 3, 4], leading: false, trailing: true, prevDisabled: false, nextDisabled: false, rows: PAGE_SIZE },
  { page: 4, numbers: [1, 3, 4, 5], leading: true, trailing: true, prevDisabled: false, nextDisabled: false, rows: PAGE_SIZE },
  { page: LAST_PAGE, numbers: [1, 4, 5], leading: true, trailing: false, prevDisabled: false, nextDisabled: true, rows: LAST_PAGE_ROWS },
];

test('OBS-E2E-027: trace list pager windows forward without an endless page count', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-027', area: 'observe',
    userGoal: 'A developer paging through a large trace list always knows where they are and when they have reached the end',
    steps: ['seed 45 traces into one project over OTLP',
            "open the project's trace list",
            'set page size to 10 through the pager control',
            'walk forward one page at a time via Next to the true last page',
            'read the page-number window, ellipses and Next/Previous state at every page',
            'step back from the last page and walk forward again',
            'change the page size and confirm the API and the pager both follow'],
    backendChecks: ['all 45 seeded trace_ids present in CH `spans` (FINAL) under the auto-created project',
                    'project row auto-created in PG tracer_project, scoped to the actor org'],
  }),
}, async ({ page, actor, probe }) => {
  // Chains the seed's 45 s ingest wait + navigation + up to 5x UI_READY across the page walk,
  // past the config's 120s default; without this a slow run ends as a bare
  // timeout instead of the assertion that actually ran out.
  test.setTimeout(300_000);
  const req = await request.newContext();

  const projectId = await test.step('seed: 45 traces in one project', () =>
    seedTraceProject(req, probe, actor, TOTAL_TRACES, 'obs4'));

  // Primary and compare grids stay mounted to preserve view state; scope to
  // the visible grid the same way trace-ingestion.spec.ts and
  // span-filter-parity.spec.ts do.
  const traceNames = page.locator('.clean-data-table:visible .ag-row [col-id="trace_name"]');

  await test.step('UI: open the project trace list, default page size', async () => {
    await page.goto(`/dashboard/observe/${projectId}/llm-tracing?tab=traces&selectedTab=trace`,
      { waitUntil: 'domcontentloaded' });
    // Attach mode runs against the dev Vite server, which mounts the React
    // Query devtools toggle as a fixed-position overlay. It floats over the
    // pager (also pinned to the bottom of the grid) and intercepts clicks on
    // Next/page-size — irrelevant dev tooling, not part of the product.
    await page.addStyleTag({ content: '.tsqd-parent-container { display: none !important; }' });
    // 45 seeded rows > the default 25-per-page, so the first paint is a full page.
    await expect(traceNames).toHaveCount(25, { timeout: UI_READY });
  });

  await test.step('UI: drop to page size 10 through the control', async () => {
    const resized = page.waitForResponse(
      (r) => isTraceListResponse(r, { project_id: projectId, page_size: 10 }),
      { timeout: UI_READY });
    await selectPageSize(page, '10');
    await resized;
    await expect(traceNames).toHaveCount(PAGE_SIZE, { timeout: UI_READY });
  });

  // Assertion 1: page 1 renders `[1] 2 …` — current page 1, page 2 numbered,
  // trailing ellipsis (more pages exist beyond what's proven).
  await test.step('page 1: [1] 2 … — current page, one proven neighbour, trailing ellipsis', async () => {
    const pager = await readPager(page);
    const expected = EXPECTED_WINDOWS[0];
    expect(pager.numbers).toEqual(expected.numbers);
    expect(pager.current).toBe(expected.page);
    expect(pager.leadingEllipsis).toBe(expected.leading);
    expect(pager.trailingEllipsis).toBe(expected.trailing);
    expect(pager.prevDisabled).toBe(expected.prevDisabled);
    expect(pager.nextDisabled).toBe(expected.nextDisabled);
  });

  for (let i = 1; i < EXPECTED_WINDOWS.length; i += 1) {
    const expected = EXPECTED_WINDOWS[i];
    // eslint-disable-next-line no-await-in-loop
    await test.step(`page ${expected.page}: walk forward via Next`, async () => {
      // Cursor-mode requests beyond page 1 carry an opaque `cursor=` token
      // instead of `page_number` (pinned off the running app — see the
      // network capture in task-8-report.md), so match on the endpoint and
      // project only; only one page-load request is in flight per click.
      const advanced = page.waitForResponse(
        (r) => isTraceListResponse(r, { project_id: projectId }),
        { timeout: UI_READY });
      await pagerButton(page, 'Next page').click();
      await advanced;
      await waitForCurrentPage(page, expected.page);
      await expect(traceNames).toHaveCount(expected.rows, { timeout: UI_READY });

      const pager = await readPager(page);

      // Assertion 2: the window never exceeds five page numbers (four plus
      // the furthest-visited-page boundary) and always includes page 1. A
      // pure forward walk never actually reaches five — the frontier always
      // equals the current page here — so this is the same bound `<= 4` would
      // give for this walk; the wider cap is what OBS-E2E-036 exercises.
      expect(pager.numbers.length).toBeLessThanOrEqual(5);
      expect(pager.numbers).toContain(1);
      // Assertion 5: the highest page number offered never exceeds currentPage + 1.
      expect(Math.max(...pager.numbers)).toBeLessThanOrEqual(expected.page + 1);

      expect(pager.numbers).toEqual(expected.numbers);
      expect(pager.current).toBe(expected.page);
      // Assertion 3: a gap (leading ellipsis) opens once the window leaves page 1.
      expect(pager.leadingEllipsis).toBe(expected.leading);
      expect(pager.trailingEllipsis).toBe(expected.trailing);
      expect(pager.prevDisabled).toBe(expected.prevDisabled);
      expect(pager.nextDisabled).toBe(expected.nextDisabled);

      // PAG-01/NEG-02/NEG-06: the window is exactly `{1} ∪ {cur-1, cur, cur+1}`
      // (clipped to what Next has actually proven), derived independently
      // from `windowedPageNumbers`'s own formula rather than read back off
      // the hand-authored EXPECTED_WINDOWS table above — this is what proves
      // that table is itself correct, not just self-consistent.
      const provenHighest = expected.nextDisabled ? expected.page : expected.page + 1;
      const formulaWindow = Array.from(
        new Set([1, expected.page - 1, expected.page, provenHighest].filter((n) => n >= 1)),
      ).sort((a, b) => a - b);
      expect(pager.numbers).toEqual(formulaWindow);
      // NEG-02: the trailing ellipsis is present at every page except the
      // terminal one — i.e. exactly when Next is still enabled.
      expect(pager.trailingEllipsis).toBe(!expected.nextDisabled);
    });
  }
  // NEG-06 (no ellipsis on the terminal page) is asserted below in "final
  // page: trailing ellipsis gone, Next disabled" — the last iteration above
  // already covers every non-terminal page.

  // Assertion 4 (the most important one): on the true last page the trailing
  // ellipsis is gone and Next is disabled — the only signal the user has
  // reached the end.
  await test.step('final page: trailing ellipsis gone, Next disabled', async () => {
    const pager = await readPager(page);
    expect(pager.trailingEllipsis).toBe(false);
    expect(pager.nextDisabled).toBe(true);
    expect(pager.current).toBe(LAST_PAGE);
    await expect(traceNames).toHaveCount(LAST_PAGE_ROWS, { timeout: UI_READY });
  });

  // The pager's state used to be last-write-wins: `hasMore`/`provenNext` were
  // set only by the page that had just been fetched, and returning to an
  // already-cached page never re-invokes the datasource. So the terminal
  // page's `false` stuck, and one click of Back permanently disabled forward
  // navigation until a refresh. Page N must look the same whether it was
  // reached walking forward or coming back.
  await test.step('back from the terminal page: forward navigation survives', async () => {
    const backTo = LAST_PAGE - 1;
    const expected = EXPECTED_WINDOWS[backTo - 1];
    await pagerButton(page, 'Previous page').click();
    await waitForCurrentPage(page, backTo);
    await expect(traceNames).toHaveCount(expected.rows, { timeout: UI_READY });

    const pager = await readPager(page);
    expect(pager.numbers).toEqual(expected.numbers);
    expect(pager.current).toBe(backTo);
    expect(pager.leadingEllipsis).toBe(expected.leading);
    // The trailing ellipsis does NOT return. It means "the end of the list is
    // unknown", and by now the walk has reached the terminal page, so it is
    // known. Next stays enabled — you can still move forward — but the two are
    // separate questions and only Next is about navigability.
    expect(pager.trailingEllipsis).toBe(false);
    expect(pager.prevDisabled).toBe(false);
    expect(pager.nextDisabled).toBe(false);

    // Not just cosmetic — Next has to actually move forward again.
    await pagerButton(page, 'Next page').click();
    await waitForCurrentPage(page, LAST_PAGE);
    await expect(traceNames).toHaveCount(LAST_PAGE_ROWS, { timeout: UI_READY });
  });

  // A page-size change must reach the API, not just relabel the control, and
  // it must restart pagination rather than leave the pager counting pages in
  // the old units. Asserted on the outgoing request and on the pager reset
  // that has to follow it.
  await test.step('page size change reaches the server and resets the pager', async () => {
    const RESIZED_PAGE_SIZE = 25;
    const resized = page.waitForResponse(
      (r) => isTraceListResponse(r, { project_id: projectId, page_size: RESIZED_PAGE_SIZE }),
      { timeout: UI_READY });
    await selectPageSize(page, String(RESIZED_PAGE_SIZE));
    await resized;

    await waitForCurrentPage(page, 1);
    await expect(traceNames).toHaveCount(RESIZED_PAGE_SIZE, { timeout: UI_READY });
    await expect(page.locator('[aria-label="Results per page"]:visible'))
      .toContainText(String(RESIZED_PAGE_SIZE));

    // 45 rows at 25/page is two pages, so the pager is back to its page-1
    // shape — counted in the *new* page size, not the old one.
    const pager = await readPager(page);
    expect(pager.numbers).toEqual([1, 2]);
    expect(pager.current).toBe(1);
    expect(pager.leadingEllipsis).toBe(false);
    expect(pager.trailingEllipsis).toBe(true);
    expect(pager.prevDisabled).toBe(true);
    expect(pager.nextDisabled).toBe(false);
  });

  await req.dispose();
});

test('OBS-E2E-028: Next stays usable through a full Back-Back-Next-Next round trip from the terminal page', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-028', area: 'observe',
    userGoal: 'A developer bouncing back and forth near the end of a trace list never loses forward navigation',
    steps: ['seed 25 traces into one project over OTLP',
            "open the project's trace list at page size 10 (3 pages)",
            'walk forward to the true last page',
            'step back twice, then forward twice',
            'confirm Next stays enabled throughout and the terminal page looks the same either way it was reached'],
    backendChecks: ['all 25 seeded trace_ids present in CH `spans` (FINAL) under the auto-created project'],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(180_000);
  const req = await request.newContext();
  const TOTAL = 25;
  const SIZE = 10;
  const TERMINAL = 3;
  const TERMINAL_ROWS = TOTAL - SIZE * (TERMINAL - 1);
  const projectId = await seedTraceProject(req, probe, actor, TOTAL, 'pag03');
  const traceNames = page.locator('.clean-data-table:visible .ag-row [col-id="trace_name"]');

  await openObserveList(page, `/dashboard/observe/${projectId}/llm-tracing?tab=traces&selectedTab=trace`);
  await expect(traceNames).toHaveCount(TOTAL, { timeout: UI_READY });

  const resized = page.waitForResponse(
    (r) => isTraceListResponse(r, { project_id: projectId, page_size: SIZE }),
    { timeout: UI_READY });
  await selectPageSize(page, String(SIZE));
  await resized;
  await expect(traceNames).toHaveCount(SIZE, { timeout: UI_READY });
  await waitForCurrentPage(page, 1);

  // AG Grid serves an already-visited page out of its own server-side block
  // cache without re-invoking the datasource (see the `pagerFlagsForPage`
  // comment in listPagerState.js), so a click that lands on a page fetched
  // earlier in this same walk produces no new network request. Only wait for
  // the pager's own DOM state, not a response — the first forward walk below
  // is the only leg guaranteed to hit the wire on every step.
  const goToNext = async (target: number) => {
    await pagerButton(page, 'Next page').click();
    await waitForCurrentPage(page, target);
  };
  const goToPrevious = async (target: number) => {
    await pagerButton(page, 'Previous page').click();
    await waitForCurrentPage(page, target);
  };

  await test.step('walk forward to the terminal page', async () => {
    const advanced = page.waitForResponse(
      (r) => isTraceListResponse(r, { project_id: projectId }),
      { timeout: UI_READY });
    await pagerButton(page, 'Next page').click();
    await advanced;
    await waitForCurrentPage(page, 2);
    const advancedAgain = page.waitForResponse(
      (r) => isTraceListResponse(r, { project_id: projectId }),
      { timeout: UI_READY });
    await pagerButton(page, 'Next page').click();
    await advancedAgain;
    await waitForCurrentPage(page, TERMINAL);
    await expect(traceNames).toHaveCount(TERMINAL_ROWS, { timeout: UI_READY });
  });

  const terminalFirstRowId = await traceNames.first().textContent();

  await test.step('Back, Back, Next, Next — Next never disables, terminal page is identical either way', async () => {
    await goToPrevious(2);
    expect((await readPager(page)).nextDisabled).toBe(false);

    await goToPrevious(1);
    expect((await readPager(page)).nextDisabled).toBe(false);

    await goToNext(2);
    expect((await readPager(page)).nextDisabled).toBe(false);

    await goToNext(TERMINAL);
    const pager = await readPager(page);
    expect(pager.nextDisabled).toBe(true);
    expect(pager.trailingEllipsis).toBe(false);
    await expect(traceNames).toHaveCount(TERMINAL_ROWS, { timeout: UI_READY });
    // NEG-07: neither control is disabled anywhere but the true endpoints —
    // Previous is enabled again (this is not page 1) and Next is disabled
    // only because this genuinely is the terminal page, not a stale leftover
    // from the earlier visit that a naive last-write-wins pager would keep.
    expect(pager.prevDisabled).toBe(false);
    expect(await traceNames.first().textContent()).toBe(terminalFirstRowId);
  });

  await req.dispose();
});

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
}, async ({ page, actor, probe }, testInfo) => {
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
}, async ({ page, actor, probe }, testInfo) => {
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
}, async ({ page, actor, probe }, testInfo) => {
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

// NOTE: the window cap asserted throughout this file (PAG-01/NEG-02,
// `pager.numbers.length` <= 5, and the `formulaWindow`/EXPECTED_WINDOWS
// shapes) is pinned to the *current* `windowedPageNumbers` formula in
// listPagerState.js, which now also draws the furthest-visited page as a
// fifth, right-hand boundary (`1 … 4 [5] 6 … 11`) once a walk returns to an
// earlier page. `EXPECTED_WINDOWS` itself needed no change: during a forward
// walk the frontier always equals the current page, so the boundary sits
// inside the window the formula already produces — the widened cap and the
// boundary-return behaviour are covered separately by OBS-E2E-036 in
// list-pagination-interaction.spec.ts.
