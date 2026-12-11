import { request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { test as scopeTest } from '../../lib/scope-actors';
import { sendTrace, type SeededTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { SESSION_LIST_PATH, USER_LIST_PATH, type Option, type UserViewportWalk, userViewportWitness, bookmarkOptions, bookmarkedPresets, bookmark, staleRange, captureRequests, identity, seedTwoDays, createViews, expectStoredUnchanged, openDefaultList, openListView, openBookmark, attachSeeded } from '../../lib/saved-view-dates';

scopeTest('OBS-E2E-048: the workspace Users list opens a preset date fresh from a bookmark or a saved view, and Custom as stored', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-048', area: 'observe',
    userGoal: 'A user who reopens the workspace Users list days later, from a bookmark or a saved view set to a preset date (Today, Yesterday, 7D…12M), sees that preset as of now, while Custom keeps its exact range',
    steps: ['send one trace now and one yesterday at noon, each from its own user, so a project auto-creates',
            `for ${bookmarkedPresets({ day: 'Today', rolling: '7D' })}, open a /dashboard/users link carrying that option with a range from ~400 days ago`,
            'save one workspace Users view per preset and Custom, all storing that range',
            'open /dashboard/users and click each saved view tab in turn',
            'wheel-scroll each nonempty complete Users API page, including a target beyond the first virtualized viewport; verify the confirmed empty Users screen for Custom'],
    backendChecks: ['both traces have all their spans in ClickHouse spans (FINAL)',
                    'each preset link and view sends every user-list request with the preset window as of now, never the stored one, and the URL date param is rewritten to it',
                    'Today lists only the today user, Yesterday only the yesterday user, and 7D–12M exactly both, among this flow\'s users',
                    'Custom links and views send and keep their stored range verbatim and list neither user',
                    'the complete wheel-scrolled rendered user-ID set equals the actual API page; a rolling view reveals the initially offscreen target; an empty API page shows the confirmed empty Users screen with no visible grid or user rows',
                    'opening the views writes nothing back: every tracer_saved_view row in PG still holds its stored range'],
  }),
}, async ({ browser, scopeActors, scopeProbe: probe }, testInfo) => {
  // SPAN_VISIBLE (15s) + 3 bookmark loads + the list load + 8 tab steps, each
  // bounded by UI_READY (12 × 60s = 720s); the rest is headroom.
  test.setTimeout(1_100_000);
  // The workspace-wide list must not inherit a previous flow's user pages.
  // Use the already-qualified test-scoped actor fixture, then reproduce the
  // virtualized busy page deterministically with the 23 controls below.
  const actor = scopeActors.owners[0];
  const context = await scopeActors.openContext(browser, scopeActors.ownerA);
  const page = await context.newPage();
  // At 900px high AG Grid's overscan mounts the entire 25-row page. Keep a
  // desktop width but a shorter viewport so the final virtualization guard
  // proves that scrolling really reveals a previously unmounted target.
  await page.setViewportSize({ width: 1440, height: 640 });
  const req = await request.newContext();
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const stored = staleRange(400);
  const seeded = await test.step('seed a trace now and one yesterday at noon',
    () => seedTwoDays(actor, probe, req, suffix));
  // Users and Sessions-view getConfig: { display: { …, dateFilter }, extra_filters }.
  const views = await createViews(actor, null, 'users', 'wsu', suffix, (option) => ({
    display: { dateFilter: { dateFilter: stored, dateOption: option } },
    extra_filters: [],
  }));
  await attachSeeded(testInfo, { ...seeded, stored, views });

  // Twenty-three controls place yesterday's target beyond the initial
  // virtualized viewport. Scrolling must reveal it; API presence alone cannot
  // satisfy the UI assertion. The two date-window targets remain unchanged.
  // Independent sends into a project that already exists, batched by 10 to
  // match list-pagination without bursting the collector.
  const controls: SeededTrace[] = [];
  for (let start = 0; start < 23; start += 10) {
    const batch = Array.from({ length: Math.min(10, 23 - start) }, (_, offset) => {
      const i = start + offset;
      const name = `e2e-svd-scroll-${suffix}-${i}-control`;
      const at = BigInt(Date.now() - 60_000 - i * 1000) * 1_000_000n;
      return sendTrace(req, {
        collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey,
        projectName: `e2e-svdates-${suffix}`, rootName: name, childName: `${name}-llm`,
        ...identity(`${name}-session`, name), startTimeUnixNano: at, endTimeUnixNano: at + 50_000_000n,
      });
    });
    controls.push(...await Promise.all(batch));
  }
  await testInfo.attach('virtualization-control-identities', {body:JSON.stringify(controls),contentType:'application/json'});
  const allSources=[seeded.today,seeded.yesterday,...controls];
  await expect.poll(async()=>{
    const spans=await probe.ch<{trace_id:string;id:string}>('SELECT trace_id,id FROM spans FINAL WHERE project_id={p:UUID}',{p:seeded.projectId});
    return spans.map(s=>`${s.trace_id}:${s.id}`).sort();
  },POLL.SPAN_VISIBLE).toEqual(allSources.flatMap(t=>t.spanIds.map(id=>`${t.traceId}:${id}`)).sort());
  const viewportState={latest:Promise.resolve([] as string[]),walks:[] as UserViewportWalk[]};userViewportWitness.set(page,viewportState);
  page.on('response',response=>{
    if(new URL(response.url()).pathname===USER_LIST_PATH&&response.request().method()!=='OPTIONS') {
      viewportState.latest=response.json().then(body=>body.result.table.map((r: {user_id: string})=>r.user_id));
    }
  });
  const { todayUser, yesterdayUser } = seeded.names;
  const both = [todayUser, yesterdayUser];
  const rows: Record<Option, string[]> = {
    Today: [todayUser], Yesterday: [yesterdayUser],
    '7D': both, '30D': both, '3M': both, '6M': both, '12M': both, Custom: [],
  };
  // The list is workspace-wide: other flows in this worker's org add users.
  const keep = (row: string) => row.endsWith(suffix);
  const requests = captureRequests(page, USER_LIST_PATH, null);

  for (const option of bookmarkOptions({ day: 'Today', rolling: '7D' })) {
    await test.step(`${option}: open the bookmarked Users link`, () => openBookmark(page, {
      option, stored, requests, rows, keep, listPath: USER_LIST_PATH, colId: 'user_id',
      dateKey: 'userDateFilter',
      url: bookmark('/dashboard/users?usersTab=all',
        { userDateFilter: { dateFilter: stored, dateOption: option } }),
    }));
  }
  await test.step('open the workspace Users list', () =>
    openDefaultList(page, '/dashboard/users?usersTab=all', USER_LIST_PATH, views[0].name));
  for (const view of views) {
    await test.step(`${view.option}: open the saved Users view`, () => openListView(page, {
      view, stored, requests, rows, keep, listPath: USER_LIST_PATH, colId: 'user_id',
      dateKey: 'userDateFilter',
    }));
  }
  await test.step('storage: opening the views wrote nothing back', () =>
    expectStoredUnchanged(probe, views, "->'display'->'dateFilter'",
      (v) => ({ dateFilter: stored, dateOption: v.option })));
  const neededScroll=viewportState.walks.filter(w=>w.dateOption==='7D'&&w.frames.length>1&&
    !w.frames[0].rows.some(r=>r.user===yesterdayUser)&&w.renderedIds.includes(yesterdayUser));
  expect(neededScroll.length,'corrected run must actually reveal previously virtualized target').toBeGreaterThan(0);
  await testInfo.attach('actual-viewport-walks',{body:JSON.stringify(viewportState.walks),contentType:'application/json'});
  await req.dispose();
});

for (const sub of [
  {
    id: 'OBS-E2E-049', subTab: 'sessions', noun: 'session', listPath: SESSION_LIST_PATH,
    query: 'userTab=sessions', dateKey: 'sessionDateFilter', colId: null, spot: { day: 'Yesterday', rolling: '30D' },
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
