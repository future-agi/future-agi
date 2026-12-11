import { request } from '@playwright/test';
import { test } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { TRACE_LIST_PATH, SPAN_LIST_PATH, type Option, bookmarkOptions, bookmarkedPresets, bookmark, staleRange, captureRequests, seedTwoDays, createViews, expectStoredUnchanged, openDefaultList, openListView, openBookmark, attachSeeded } from '../../lib/saved-view-dates';

for (const sub of [
  {
    id: 'OBS-E2E-050', subTab: 'traces' as 'traces' | 'spans' | 'sessions', noun: 'trace', listPath: TRACE_LIST_PATH,
    query: 'userTab=traces&selectedTab=trace', dateKey: 'primaryTraceDateFilter', colId: 'trace_name', spot: { day: 'Today', rolling: '3M' },
  },
  {
    id: 'OBS-E2E-051', subTab: 'spans' as 'traces' | 'spans' | 'sessions', noun: 'span', listPath: SPAN_LIST_PATH,
    query: 'userTab=traces&selectedTab=spans', dateKey: 'primarySpanDateFilter', colId: 'span_name', spot: { day: 'Yesterday', rolling: '6M' },
  },
] as const) {
  test(`${sub.id}: a user's ${sub.noun} tab opens a preset date fresh from a bookmark or a saved view, and Custom as stored`, {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: sub.id, area: 'observe',
      userGoal: `A user who reopens one end user's ${sub.noun} tab days later, from a bookmark or a saved view set to a preset date (Today, Yesterday, 7D…12M), sees that preset as of now, while Custom keeps its exact range`,
      steps: ['send one trace now and one yesterday at noon from the same end user, so a project auto-creates',
              `for ${bookmarkedPresets(sub.spot)}, open that user's ${sub.noun} tab by a link carrying that option with a range from ~400 days ago`,
              `save one user-detail ${sub.noun} view per preset and Custom, all storing that range`,
              `open the user's ${sub.noun} tab and click each saved view tab in turn`],
      backendChecks: ['both traces have all their spans in ClickHouse spans (FINAL)',
                      `each preset link and view sends every ${sub.noun}-list request with the preset window as of now, never the stored one, and the URL date param is rewritten to it`,
                      `Today lists only the today ${sub.noun}s, Yesterday only the yesterday ${sub.noun}s, and 7D–12M exactly both days`,
                      `Custom links and views send and keep their stored range verbatim and list no ${sub.noun}`,
                      'opening the views writes nothing back: every tracer_saved_view row in PG still holds its stored range'],
    }),
  }, async ({ page, actor, probe }, testInfo) => {
    // Same budget as OBS-E2E-048: SPAN_VISIBLE + 12 × UI_READY + headroom.
    test.setTimeout(1_100_000);
    const req = await request.newContext();
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const stored = staleRange(400);
    const seeded = await test.step('seed a trace now and one yesterday at noon from one user',
      () => seedTwoDays(actor, probe, req, suffix, { oneUser: true }));
    // UserDetailTabBar handleSaveViewConfirm: the sub-view's getConfig plus sub_tab.
    const views = await createViews(actor, null, 'user_detail', `ud-${sub.subTab}`, suffix, (option) => ({
      sub_tab: sub.subTab,
      display: { dateFilter: { dateFilter: stored, dateOption: option } },
      ...(sub.subTab === 'sessions' ? {} : { filters: [] }),
      extra_filters: [],
    }));
    await attachSeeded(testInfo, { ...seeded, stored, views });

    const n = seeded.names;
    const byDay: Record<string, [string[], string[]]> = {
      sessions: [[seeded.sessionIds.today], [seeded.sessionIds.yesterday]],
      traces: [[n.todayRoot], [n.yesterdayRoot]],
      spans: [[n.todayRoot, n.todayChild], [n.yesterdayRoot, n.yesterdayChild]],
    };
    const [today, yesterday] = byDay[sub.subTab];
    const both = [...today, ...yesterday];
    const rows: Record<Option, string[]> = {
      Today: today, Yesterday: yesterday,
      '7D': both, '30D': both, '3M': both, '6M': both, '12M': both, Custom: [],
    };
    const base = `/dashboard/users/${encodeURIComponent(n.todayUser)}?${sub.query}`;
    // The user detail page reads across projects, so its lists send no project_id.
    const requests = captureRequests(page, sub.listPath, null);

    for (const option of bookmarkOptions(sub.spot)) {
      await test.step(`${option}: open the bookmarked ${sub.noun} tab`, () => openBookmark(page, {
        option, stored, requests, rows, listPath: sub.listPath, colId: sub.colId,
        dateKey: sub.dateKey,
        url: bookmark(base, { [sub.dateKey]: { dateFilter: stored, dateOption: option } }),
      }));
    }
    // The user pages default to Today, which the Today view would leave
    // unchanged (no new request); start from an unrelated Custom range so
    // every view click moves the window.
    await test.step(`open the user's ${sub.noun} tab`, () => openDefaultList(page,
      bookmark(base, { [sub.dateKey]: { dateFilter: staleRange(500), dateOption: 'Custom' } }),
      sub.listPath, views[0].name));
    for (const view of views) {
      await test.step(`${view.option}: open the saved ${sub.noun} view`, () => openListView(page, {
        view, stored, requests, rows, listPath: sub.listPath, colId: sub.colId,
        dateKey: sub.dateKey,
      }));
    }
    await test.step('storage: opening the views wrote nothing back', () =>
      expectStoredUnchanged(probe, views, "->'display'->'dateFilter'",
        (v) => ({ dateFilter: stored, dateOption: v.option })));
    await req.dispose();
  });
}
