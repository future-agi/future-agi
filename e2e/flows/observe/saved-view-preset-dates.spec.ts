import { request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { UI_READY, TRACE_LIST_PATH, SPAN_LIST_PATH, TRACE_GRAPH_PATH, type Option, staleRange, toIso, presetWindows, requestWindow, captureRequests, viewTab, urlDateFilter, seedTwoDays, createViews, expectStoredUnchanged, openDefaultList, openListView, attachSeeded } from '../../lib/saved-view-dates';

test('OBS-E2E-038: a saved view opens its preset date on fresh dates, and Custom on its saved range', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-038', area: 'observe',
    userGoal: 'A user who reopens a saved trace view set to a preset date (Today, Yesterday, 7D…12M) days later sees that preset as of now, while a Custom view keeps the exact range it was saved with',
    steps: ['send one trace now and one yesterday at noon so a project auto-creates',
            'save one trace view per preset and one Custom view, all storing a range from ~400 days ago',
            'open the project trace list',
            'click each saved view tab in turn'],
    backendChecks: ['both traces have all their spans in ClickHouse spans (FINAL)',
                    'each preset view sends every trace-list request with the preset window as of now, never the stored one, and the URL date param is rewritten to it',
                    'Today lists only the today trace, Yesterday only the yesterday trace, and 7D–12M exactly both',
                    'the Custom view sends and keeps its stored range verbatim and lists neither trace',
                    'opening the views writes nothing back: every tracer_saved_view row in PG still holds its stored range'],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // SPAN_VISIBLE (15s) + navigation + 8 tab steps, each bounded by UI_READY
  // (9 × 60s = 540s), past the 120s default; the rest is headroom.
  test.setTimeout(600_000);
  const req = await request.newContext();
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const stored = staleRange(400);
  const seeded = await test.step('seed a trace now and one yesterday at noon',
    () => seedTwoDays(actor, probe, req, suffix));
  const views = await createViews(actor, seeded.projectId, 'traces', 'tr', suffix, (option) => ({
    display: { viewMode: 'graph', dateFilter: { dateFilter: stored, dateOption: option } },
    filters: [], extra_filters: [],
  }));
  await attachSeeded(testInfo, { ...seeded, stored, views });

  const { todayRoot, yesterdayRoot } = seeded.names;
  const both = [todayRoot, yesterdayRoot];
  const rows: Record<Option, string[]> = {
    Today: [todayRoot], Yesterday: [yesterdayRoot],
    '7D': both, '30D': both, '3M': both, '6M': both, '12M': both, Custom: [],
  };
  const requests = captureRequests(page, TRACE_LIST_PATH, seeded.projectId);

  await test.step('open the project trace list', async () => {
    await openDefaultList(page, `/dashboard/observe/${seeded.projectId}/llm-tracing?tab=traces`,
      TRACE_LIST_PATH, views[0].name);
  });
  for (const view of views) {
    await test.step(`${view.option}: open the saved view`, () => openListView(page, {
      view, dateKey: 'primaryTraceDateFilter', stored, requests,
      listPath: TRACE_LIST_PATH, colId: 'trace_name', rows,
    }));
  }
  await test.step('storage: opening the views wrote nothing back', () =>
    expectStoredUnchanged(probe, views, "->'display'->'dateFilter'",
      (v) => ({ dateFilter: stored, dateOption: v.option })));
  await req.dispose();
});

test('OBS-E2E-039: a saved span view opens its preset date on fresh dates, and Custom on its saved range', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-039', area: 'observe',
    userGoal: 'A user who reopens a saved span view set to a preset date (Today, Yesterday, 7D…12M) days later sees that preset as of now, while a Custom view keeps the exact range it was saved with',
    steps: ['send one trace now and one yesterday at noon so a project auto-creates',
            'save one span view per preset and one Custom view, all storing a range from ~400 days ago',
            'open the project span list',
            'click each saved view tab in turn'],
    backendChecks: ['both traces have all their spans in ClickHouse spans (FINAL)',
                    'each preset view sends every span-list request with the preset window as of now, never the stored one, and the URL date param is rewritten to it',
                    'Today lists only the today spans, Yesterday only the yesterday spans, and 7D–12M exactly all four',
                    'the Custom view sends and keeps its stored range verbatim and lists no span',
                    'opening the views writes nothing back: every tracer_saved_view row in PG still holds its stored range'],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Same budget as OBS-E2E-038: SPAN_VISIBLE + 9 × UI_READY + headroom.
  test.setTimeout(600_000);
  const req = await request.newContext();
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const stored = staleRange(400);
  const seeded = await test.step('seed a trace now and one yesterday at noon',
    () => seedTwoDays(actor, probe, req, suffix));
  const views = await createViews(actor, seeded.projectId, 'spans', 'sp', suffix, (option) => ({
    display: { viewMode: 'graph', dateFilter: { dateFilter: stored, dateOption: option } },
    filters: [], extra_filters: [],
  }));
  await attachSeeded(testInfo, { ...seeded, stored, views });

  const { todayRoot, todayChild, yesterdayRoot, yesterdayChild } = seeded.names;
  const all = [todayRoot, todayChild, yesterdayRoot, yesterdayChild];
  const rows: Record<Option, string[]> = {
    Today: [todayRoot, todayChild], Yesterday: [yesterdayRoot, yesterdayChild],
    '7D': all, '30D': all, '3M': all, '6M': all, '12M': all, Custom: [],
  };
  const requests = captureRequests(page, SPAN_LIST_PATH, seeded.projectId);

  await test.step('open the project span list', async () => {
    await openDefaultList(page,
      `/dashboard/observe/${seeded.projectId}/llm-tracing?tab=traces&selectedTab=spans`,
      SPAN_LIST_PATH, views[0].name);
  });
  for (const view of views) {
    await test.step(`${view.option}: open the saved view`, () => openListView(page, {
      view, dateKey: 'primarySpanDateFilter', stored, requests,
      listPath: SPAN_LIST_PATH, colId: 'span_name', rows,
    }));
  }
  await test.step('storage: opening the views wrote nothing back', () =>
    expectStoredUnchanged(probe, views, "->'display'->'dateFilter'",
      (v) => ({ dateFilter: stored, dateOption: v.option })));
  await req.dispose();
});

test('OBS-E2E-040: a saved compare view opens its compare preset date on fresh dates, and a Custom compare range as saved', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-040', area: 'observe',
    userGoal: 'A user who reopens a saved trace view in compare mode days later sees its compare preset (Today, Yesterday, 7D…12M) as of now, while a Custom compare range stays exactly as saved',
    steps: ['send one trace now and one yesterday at noon so a project auto-creates',
            'save one compare-mode trace view per compare preset and one with a Custom compare range, all storing a compare range from ~400 days ago and a Custom primary range from ~500 days ago',
            'open the project trace list',
            'click each saved view tab in turn'],
    backendChecks: ['both traces have all their spans in ClickHouse spans (FINAL)',
                    'each compare preset view sends the compare graph request with the preset window as of now and no graph request with the stored compare window, and the URL compare date param is rewritten to it',
                    'the Custom compare view keeps its stored compare range in the URL and sends a graph request with it',
                    'opening the views writes nothing back: every tracer_saved_view row in PG still holds its stored compare range'],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Same budget as OBS-E2E-038: SPAN_VISIBLE + 9 × UI_READY + headroom.
  test.setTimeout(600_000);
  const req = await request.newContext();
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const stored = staleRange(400);
  // The primary range differs from the compare range, so a graph request
  // carrying the stored compare window can only be the compare graph.
  const primary = staleRange(500);
  const seeded = await test.step('seed a trace now and one yesterday at noon',
    () => seedTwoDays(actor, probe, req, suffix));
  const views = await createViews(actor, seeded.projectId, 'traces', 'cmp', suffix, (option) => ({
    display: {
      viewMode: 'graph', showCompare: true,
      dateFilter: { dateFilter: primary, dateOption: 'Custom' },
    },
    filters: [], extra_filters: [],
    compare_filters: [], compare_extra_filters: [],
    compare_date_filter: { dateFilter: stored, dateOption: option },
  }));
  await attachSeeded(testInfo, { ...seeded, stored, primary, views });
  const graphRequests = captureRequests(page, TRACE_GRAPH_PATH, seeded.projectId);
  const sentWindows = () => graphRequests.map(requestWindow);

  await test.step('open the project trace list', async () => {
    await page.goto(`/dashboard/observe/${seeded.projectId}/llm-tracing?tab=traces`,
      { waitUntil: 'domcontentloaded' });
    await expect(viewTab(page, views[0].name)).toBeVisible({ timeout: UI_READY });
  });
  for (const view of views) {
    await test.step(`${view.option}: open the saved compare view`, async () => {
      const before = await presetWindows(page);
      graphRequests.length = 0;
      await viewTab(page, view.name).click();
      await expect.poll(() => urlDateFilter(page, 'compareTraceDateFilter')?.dateOption,
        { timeout: UI_READY }).toBe(view.option);

      if (view.option === 'Custom') {
        expect(urlDateFilter(page, 'compareTraceDateFilter'))
          .toEqual({ dateFilter: stored, dateOption: 'Custom' });
        await expect.poll(sentWindows, { timeout: UI_READY }).toContainEqual(toIso(stored));
        return;
      }
      // No list request marks the compare rewrite, so wait for the URL to
      // leave the stored range before asserting what it moved to.
      await expect.poll(() => urlDateFilter(page, 'compareTraceDateFilter'),
        { timeout: UI_READY }).not.toEqual({ dateFilter: stored, dateOption: view.option });
      const after = await presetWindows(page);
      const candidates = [before[view.option], after[view.option]];
      expect(candidates.map((w) => ({ dateFilter: w.local, dateOption: view.option })),
        `URL compare date filter for ${view.option}`)
        .toContainEqual(urlDateFilter(page, 'compareTraceDateFilter'));
      await expect.poll(
        () => candidates.some((w) => sentWindows().some((s) => JSON.stringify(s) === JSON.stringify(w.iso))),
        { timeout: UI_READY }).toBe(true);
      expect(sentWindows(), `no graph request with the stored compare window for ${view.option}`)
        .not.toContainEqual(toIso(stored));
    });
  }
  await test.step('storage: opening the views wrote nothing back', () =>
    expectStoredUnchanged(probe, views, "->'compare_date_filter'",
      (v) => ({ dateFilter: stored, dateOption: v.option })));
  await req.dispose();
});
