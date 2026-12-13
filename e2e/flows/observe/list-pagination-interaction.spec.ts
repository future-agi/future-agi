import { request } from '@playwright/test';
import type { Locator, Page } from '@playwright/test';
import { E2E } from '../../lib/env';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { PAGER_VIEWPORT, UI_READY, openObserveList, pagerButton, readPager, selectPageSize, waitForCurrentPage } from '../../lib/pager';
import { StateProbe } from '../../lib/state-probe';
import { isTraceListRequest, isTraceListResponse, seedTraceProject, traceListParams } from '../../lib/trace-list-seed';
test.use({ viewport: PAGER_VIEWPORT }); // why this size: lib/pager.ts

// Split from list-pagination.spec.ts so the two halves can run on different
// shards; the seed and the trace list request matchers are shared in
// lib/trace-list-seed.ts.

/** The `<Stack>` that owns Previous, the page numbers, both ellipses and
 * Next — the "pager subtree" INT-01/INT-02/INT-03 attach listeners and
 * observers to. Derived from Previous page's own DOM ancestry rather than a
 * dedicated test id, since nothing about this container is otherwise
 * addressable. */
function pagerRoot(page: Page): Locator {
  return pagerButton(page, 'Previous page').locator(
    'xpath=ancestor::div[contains(concat(" ", normalize-space(@class), " "), " MuiStack-root ")][1]',
  );
}

/**
 * Installs capture-phase `pointerdown`/`pointerup`/`click` counters on the
 * pager root (INT-01/INT-02). Capture phase so a remounted label between
 * press and release still gets counted by the (stable) ancestor listener,
 * even though the label itself changed identity.
 */
async function installDwellCounters(page: Page): Promise<void> {
  const root = pagerRoot(page);
  await root.evaluate((el) => {
    const w = window as unknown as { __dwellCounts?: Record<string, number> };
    w.__dwellCounts = { pointerdown: 0, pointerup: 0, click: 0 };
    (['pointerdown', 'pointerup', 'click'] as const).forEach((type) => {
      el.addEventListener(type, () => {
        w.__dwellCounts![type] += 1;
      }, true);
    });
  });
}

async function resetDwellCounters(page: Page): Promise<void> {
  await page.evaluate(() => {
    (window as unknown as { __dwellCounts: Record<string, number> }).__dwellCounts =
      { pointerdown: 0, pointerup: 0, click: 0 };
  });
}

async function readDwellCounters(page: Page): Promise<{ pointerdown: number; pointerup: number; click: number }> {
  return page.evaluate(() => (
    window as unknown as { __dwellCounts: { pointerdown: number; pointerup: number; click: number } }
  ).__dwellCounts);
}

// INT-06: cellHeight is a URL-backed display preference on LLMTracingView.
// TraceGrid renders both the `cell-wrap` class on its root Box and the pager
// below it. A transition of that class proves a React commit, not merely an
// AG Grid animation. Notify the router without moving the pressed mouse,
// opening a menu over the click target, or navigating to a new document.
// The grid sits in its own wrapper Box inside that root, so the root is the
// innermost element that holds both the visible grid and the pager's Next
// button (ancestors come first in document order, so it is the last match).
async function driveGridRenders(page: Page, cycles: number): Promise<void> {
  const root = page.locator('div')
    .filter({ has: page.locator('.clean-data-table:visible') })
    .filter({ has: pagerButton(page, 'Next page') })
    .last();
  await expect(root).not.toContainClass('cell-wrap'); // default Short height
  for (let i = 0; i < cycles; i += 1) {
    for (const height of ['Medium', 'Short']) {
      await page.evaluate((value) => {
        const url = new URL(location.href);
        url.searchParams.set('cellHeight', value);
        history.replaceState(history.state, '', url);
        window.dispatchEvent(new PopStateEvent('popstate', { state: history.state }));
      }, height);
      const commit = expect(root, `INT-06: TraceGrid must render ${height} rows`);
      if (height === 'Medium') await commit.toContainClass('cell-wrap');
      else await commit.not.toContainClass('cell-wrap');
      // Pace the observation (~1.5s for ten cycles, ~300ms for two).
      // The assertion above, not this delay, acknowledges each render.
      await page.waitForTimeout(75);
    }
  }
}

async function dwellClick(page: Page, button: Locator): Promise<void> {
  await expect(button).toBeEnabled();
  await button.scrollIntoViewIfNeeded();
  const box = await button.boundingBox();
  if (!box) throw new Error('dwellClick: button has no bounding box (not visible?)');
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.down();
  try {
    await driveGridRenders(page, 2);
  } finally {
    await page.mouse.up();
  }
}

// Both 15-trace tests are read-only against the trace list and pager DOM, so
// seed one 15-trace project once for the pair instead of sending 30 traces.
test.describe('15-trace pager interactions', () => {
  test.describe.configure({ mode: 'serial' });
  const TOTAL = 15;
  let sharedProjectId = '';

  test.beforeAll(async ({ actor }) => {
    test.setTimeout(120_000);
    const req = await request.newContext();
    const probe = new StateProbe({ api: actor.api, chUrl: E2E.chUrl,
      chDatabase: E2E.chDatabase, chPassword: E2E.chPassword, pgUrl: E2E.pgUrl,
      catalogChUrl: E2E.catalogChUrl, catalogChDatabase: E2E.catalogChDatabase });
    try {
      sharedProjectId = await seedTraceProject(req, probe, actor, TOTAL, 'int15');
    } finally {
      await Promise.allSettled([probe.dispose(), req.dispose()]);
    }
  });

  test('OBS-E2E-031: the Next label DOM node survives ~1.5s of ancestor re-render churn', {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'OBS-E2E-031', area: 'observe',
      userGoal: "A developer's pointer never lands on a button whose label React just tore down and rebuilt underneath it",
      steps: ['seed 15 traces into one project over OTLP',
              "open the project's trace list at page size 10 (Next enabled)",
              "capture the Next label's DOM node and observe it while alternating row heights for ~1.5s",
              'verify each row-height change re-renders the pager ancestor (INT-06)',
              'confirm the node is never removed from the DOM and stays connected'],
      backendChecks: ['all 15 seeded trace_ids present in CH `spans` (FINAL) under the auto-created project'],
    }),
  }, async ({ page }) => {
    test.setTimeout(120_000);
    const SIZE = 10;
    const projectId = sharedProjectId;
    const traceNames = page.locator('.clean-data-table:visible .ag-row [col-id="trace_name"]');

    await openObserveList(page, `/dashboard/observe/${projectId}/llm-tracing?tab=traces&selectedTab=trace`);
    await expect(traceNames).toHaveCount(TOTAL, { timeout: UI_READY });

    const resized = page.waitForResponse(
      (r) => isTraceListResponse(r, { project_id: projectId, page_size: SIZE }),
      { timeout: UI_READY });
    await selectPageSize(page, String(SIZE));
    await resized;
    await expect(traceNames).toHaveCount(SIZE, { timeout: UI_READY });
    expect((await readPager(page)).nextDisabled).toBe(false);

    // Install the observer before the first commit and keep it armed through
    // the last one, even on a slow runner. Ripple spans aren't label remounts.
    const observation = await pagerButton(page, 'Next page').evaluateHandle((button) => {
      const label = button.querySelector('div');
      if (!label) throw new Error('Next button has no label');
      let removed = false;
      const observer = new MutationObserver((records) => {
        if (records.some((r) => Array.from(r.removedNodes).some((node) => node.contains(label)))) removed = true;
      });
      observer.observe(button, { childList: true, subtree: true });
      return () => {
        observer.disconnect();
        return { removed, connected: label.isConnected, sameLabel: button.querySelector('div') === label };
      };
    });
    await driveGridRenders(page, 10);
    expect(await observation.evaluate((finish) => finish())).toEqual({
      removed: false, connected: true, sameLabel: true,
    });
  });

  test('OBS-E2E-032: a real dwell-click on Next/Back actually fires a click, not just a press', {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'OBS-E2E-032', area: 'observe',
      userGoal: "A developer's mouse press on Back/Next always produces a click, even while the ancestor is mid-re-render",
      steps: ['seed 15 traces into one project over OTLP',
              "open the project's trace list at page size 10",
              'install capture-phase pointer/click counters on the pager root',
              'hold Next down while changing row heights and verifying the ancestor re-renders, then release',
              'confirm the page advanced with one press, release and click',
              'repeat the same dwell-click on Back and confirm the pager returns to page 1'],
      backendChecks: ['all 15 seeded trace_ids present in CH `spans` (FINAL) under the auto-created project'],
    }),
  }, async ({ page }) => {
    test.setTimeout(120_000);
    const SIZE = 10;
    const projectId = sharedProjectId;
    const traceNames = page.locator('.clean-data-table:visible .ag-row [col-id="trace_name"]');

    await openObserveList(page, `/dashboard/observe/${projectId}/llm-tracing?tab=traces&selectedTab=trace`);
    await expect(traceNames).toHaveCount(TOTAL, { timeout: UI_READY });

    const resized = page.waitForResponse(
      (r) => isTraceListResponse(r, { project_id: projectId, page_size: SIZE }),
      { timeout: UI_READY });
    await selectPageSize(page, String(SIZE));
    await resized;
    await expect(traceNames).toHaveCount(SIZE, { timeout: UI_READY });

    await installDwellCounters(page);

    await test.step('INT-01/INT-02: dwell-click Next actually advances the page', async () => {
      await resetDwellCounters(page);
      await Promise.all([
        page.waitForResponse((r) => isTraceListResponse(r, { project_id: projectId }), { timeout: UI_READY }),
        dwellClick(page, pagerButton(page, 'Next page')),
      ]);
      await waitForCurrentPage(page, 2);
      const counts = await readDwellCounters(page);
      // INT-02: distinguishes "the press landed but no click fired" (the bug)
      // from "the click fired and the handler was wrong" — assert the raw
      // counters, not just that the page moved.
      expect(counts).toEqual({ pointerdown: 1, pointerup: 1, click: 1 });
    });

    await test.step('INT-01/INT-02: dwell-click Back actually returns to page 1', async () => {
      // Page 1 was already fetched on initial load, so AG Grid serves it back
      // out of its own server-side block cache rather than re-invoking the
      // datasource (see the `pagerFlagsForPage` comment in listPagerState.js) —
      // unlike the Next leg above, this click is not guaranteed to hit the
      // wire, so only the pager's own DOM state is awaited here.
      await resetDwellCounters(page);
      await dwellClick(page, pagerButton(page, 'Previous page'));
      await waitForCurrentPage(page, 1);
      const counts = await readDwellCounters(page);
      expect(counts).toEqual({ pointerdown: 1, pointerup: 1, click: 1 });
    });
  });
});

// Both 45-trace tests are read-only against the trace list and pager controls,
// so seed one 45-trace project once for the pair instead of sending 90 traces.
test.describe('45-trace pager interactions', () => {
  test.describe.configure({ mode: 'serial' });
  const TOTAL = 45;
  let sharedProjectId = '';

  test.beforeAll(async ({ actor }) => {
    test.setTimeout(180_000);
    const req = await request.newContext();
    const probe = new StateProbe({ api: actor.api, chUrl: E2E.chUrl,
      chDatabase: E2E.chDatabase, chPassword: E2E.chPassword, pgUrl: E2E.pgUrl,
      catalogChUrl: E2E.catalogChUrl, catalogChDatabase: E2E.catalogChDatabase });
    try {
      sharedProjectId = await seedTraceProject(req, probe, actor, TOTAL, 'int45');
    } finally {
      await Promise.allSettled([probe.dispose(), req.dispose()]);
    }
  });

  test('OBS-E2E-035: changing the date filter resets pagination to page 1 and drops the old cursor', {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'OBS-E2E-035', area: 'observe',
      userGoal: 'A developer who narrows the date range never sees stale rows or a stale page position from the filter they just replaced',
      steps: ['seed 45 traces into one project over OTLP',
              "open the project's trace list at page size 10, date range Past 12M",
              'walk forward three pages (into the window where a leading ellipsis has opened)',
              'switch the date filter to Past 30D',
              'confirm the pager resets to page 1 with its page-1 shape, and the resulting request carries no stale cursor'],
      backendChecks: ['all 45 seeded trace_ids present in CH `spans` (FINAL) under the auto-created project'],
    }),
  }, async ({ page }, testInfo) => {
    test.setTimeout(180_000);
    const SIZE = 10;
    const projectId = sharedProjectId;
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

    await test.step('set the date range to Past 12M', async () => {
      const toTwelveMonths = page.waitForResponse(
        (r) => isTraceListResponse(r, { project_id: projectId }),
        { timeout: UI_READY });
      await page.getByRole('button', { name: 'Past 7D' }).click();
      await page.getByRole('menuitem', { name: 'Past 12M' }).click();
      await toTwelveMonths;
      await expect(traceNames).toHaveCount(SIZE, { timeout: UI_READY });
      await waitForCurrentPage(page, 1);
    });

    await test.step('walk forward three pages, opening a leading ellipsis', async () => {
      for (const target of [2, 3, 4]) {
        const advanced = page.waitForResponse(
          (r) => isTraceListResponse(r, { project_id: projectId }),
          { timeout: UI_READY });
        // eslint-disable-next-line no-await-in-loop
        await pagerButton(page, 'Next page').click();
        // eslint-disable-next-line no-await-in-loop
        await advanced;
        // eslint-disable-next-line no-await-in-loop
        await waitForCurrentPage(page, target);
      }
      const pager = await readPager(page);
      expect(pager.current).toBe(4);
      expect(pager.leadingEllipsis).toBe(true);
    });

    await test.step('switch the date filter — pagination resets, no stale cursor on the wire', async () => {
      // Wait on the request, not an ok() response: a non-2xx answer then fails on
      // the status assertion below with its code, not as an unexplained timeout.
      const afterFilter = page.waitForRequest(
        (r) => isTraceListRequest(r, { project_id: projectId }),
        { timeout: UI_READY });
      await page.getByRole('button', { name: 'Past 12M' }).click();
      await page.getByRole('menuitem', { name: 'Past 30D' }).click();
      const listRequest = await afterFilter;
      const response = await listRequest.response();
      await testInfo.attach('post-filter-list', {
        body: JSON.stringify({
          page_number: traceListParams(listRequest).page_number ?? null,
          status: response?.status() ?? null,
        }),
        contentType: 'application/json',
      });
      expect(response?.status(), 'trace list status after the date-filter change').toBe(200);

      // The result set is unchanged (all 45 traces are recent), so the reset
      // page 1 has the exact same shape as any fresh page 1 in this file —
      // proof this is a real reset, not a coincidental smaller window.
      await waitForCurrentPage(page, 1);
      await expect(traceNames).toHaveCount(SIZE, { timeout: UI_READY });
      const pager = await readPager(page);
      expect(pager.current).toBe(1);
      expect(pager.numbers).toEqual([1, 2]);
      expect(pager.leadingEllipsis).toBe(false);

      // The part a UI-only assertion would miss: a stale cursor from the old
      // (pre-filter) page 4 would silently keep returning rows from the old
      // result set. A fresh filter's page-1 request never carries a `cursor` field
      // (listCursorPagination.js `requestParams`, the `pageNumber === 0` branch).
      expect(traceListParams(listRequest)).not.toHaveProperty('cursor');
    });
  });

  test('OBS-E2E-036: the furthest-visited page reappears as a boundary after walking back to page 1', {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'OBS-E2E-036', area: 'observe',
      userGoal: 'A developer who has already paged deep into a trace list and jumps back to page 1 can still return straight to the page they left off on',
      steps: ['seed 45 traces into one project over OTLP',
              "open the project's trace list at page size 10 (5 pages)",
              'walk forward via Next to the true last page (page 5)',
              'jump directly back to page 1 via the pager',
              'confirm page 5 is offered as a right-hand boundary button, is clickable, and navigating to it lands on the true last page again'],
      backendChecks: ['all 45 seeded trace_ids present in CH `spans` (FINAL) under the auto-created project'],
    }),
  }, async ({ page }) => {
    test.setTimeout(180_000);
    const SIZE = 10;
    const LAST = 5;
    const projectId = sharedProjectId;
    const traceNames = page.locator('.clean-data-table:visible .ag-row [col-id="trace_name"]');

    await openObserveList(page, `/dashboard/observe/${projectId}/llm-tracing?tab=traces&selectedTab=trace`);
    await expect(traceNames).toHaveCount(25, { timeout: UI_READY });

    await test.step('drop to page size 10 (5 pages)', async () => {
      const resized = page.waitForResponse(
        (r) => isTraceListResponse(r, { project_id: projectId, page_size: SIZE }),
        { timeout: UI_READY });
      await selectPageSize(page, String(SIZE));
      await resized;
      await expect(traceNames).toHaveCount(SIZE, { timeout: UI_READY });
      await waitForCurrentPage(page, 1);
    });

    await test.step('walk forward to the true last page', async () => {
      for (const target of [2, 3, 4, LAST]) {
        const advanced = page.waitForResponse(
          (r) => isTraceListResponse(r, { project_id: projectId }),
          { timeout: UI_READY });
        // eslint-disable-next-line no-await-in-loop
        await pagerButton(page, 'Next page').click();
        // eslint-disable-next-line no-await-in-loop
        await advanced;
        // eslint-disable-next-line no-await-in-loop
        await waitForCurrentPage(page, target);
      }
      const pager = await readPager(page);
      expect(pager.current).toBe(LAST);
      expect(pager.nextDisabled).toBe(true);
      expect(pager.trailingEllipsis).toBe(false);
    });

    await test.step('jump straight back to page 1', async () => {
      // Page 1 was fetched during the initial load and is still cached
      // client-side, so this click is not guaranteed to hit the wire — wait on
      // the pager's own DOM state, not a response (same reasoning as the
      // cached-page legs in OBS-E2E-028/OBS-E2E-032/OBS-E2E-034).
      await pagerButton(page, 'Go to page 1').click();
      await waitForCurrentPage(page, 1);
      await expect(traceNames).toHaveCount(SIZE, { timeout: UI_READY });
    });

    await test.step(`page ${LAST} reappears as a boundary, is clickable, and navigates`, async () => {
      const boundary = pagerButton(page, `Go to page ${LAST}`);
      await expect(boundary).toBeVisible();
      await expect(boundary).toBeEnabled();
      // The boundary sits beyond the ordinary `{1} ∪ {cur-1, cur, cur+1}`
      // window (here just `[1, 2]`), so its gap must be the dedicated
      // boundary-ellipsis test id, not the leading-ellipsis one PAG-01 uses.
      await expect(page.getByTestId('pager-boundary-ellipsis').filter({ visible: true }))
        .toHaveCount(1);
      await expect(page.getByTestId('pager-leading-ellipsis').filter({ visible: true }))
        .toHaveCount(0);

      // Page 5 was also fetched during the forward walk and is cached, so this
      // click too is not guaranteed to hit the wire (same reasoning as above).
      await boundary.click();
      await waitForCurrentPage(page, LAST);
      await expect(traceNames).toHaveCount(TOTAL - SIZE * (LAST - 1), { timeout: UI_READY });

      const finalPager = await readPager(page);
      expect(finalPager.current).toBe(LAST);
      expect(finalPager.nextDisabled).toBe(true);
      expect(finalPager.trailingEllipsis).toBe(false);
    });
  });
});
