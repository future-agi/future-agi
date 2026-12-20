import { request } from '@playwright/test';
import { test } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { SESSION_LIST_PATH, USER_LIST_PATH, type Option, staleRange, captureRequests, seedTwoDays, createViews, expectStoredUnchanged, openDefaultList, openListView, attachSeeded } from '../../lib/saved-view-dates';

for (const surface of [
  {
    id: 'OBS-E2E-041', tabType: 'sessions', label: 'ses', noun: 'session',
    route: 'sessions', dateKey: 'sessionDateFilter', listPath: SESSION_LIST_PATH,
    colId: null, today: 'today', yesterday: 'yesterday',
  },
  {
    id: 'OBS-E2E-042', tabType: 'users', label: 'usr', noun: 'user',
    route: 'users', dateKey: 'userDateFilter', listPath: USER_LIST_PATH,
    colId: 'user_id', today: 'todayUser', yesterday: 'yesterdayUser',
  },
] as const) {
  test(`${surface.id}: a saved ${surface.noun} view opens its preset date on fresh dates, and Custom on its saved range`, {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: surface.id, area: 'observe',
      userGoal: `A user who reopens a saved ${surface.noun} view set to a preset date (Today, Yesterday, 7D…12M) days later sees that preset as of now, while a Custom view keeps the exact range it was saved with`,
      steps: [`send one trace now and one yesterday at noon, each with its own ${surface.noun}, so a project auto-creates`,
              `save one ${surface.noun} view per preset and one Custom view, all storing a range from ~400 days ago`,
              `open the project ${surface.noun} list`,
              'click each saved view tab in turn'],
      backendChecks: ['both traces have all their spans in ClickHouse spans (FINAL)',
                      `each preset view sends every ${surface.noun}-list request with the preset window as of now, never the stored one, and the URL date param is rewritten to it`,
                      `Today lists only the today ${surface.noun}, Yesterday only the yesterday ${surface.noun}, and 7D–12M exactly both`,
                      `the Custom view sends and keeps its stored range verbatim and lists neither ${surface.noun}`,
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
    // Sessions-view.jsx / UsersView.jsx getConfig: { display: { …, dateFilter }, extra_filters }.
    const views = await createViews(actor, seeded.projectId, surface.tabType, surface.label, suffix,
      (option) => ({
        display: { dateFilter: { dateFilter: stored, dateOption: option } },
        extra_filters: [],
      }));
    await attachSeeded(testInfo, { ...seeded, stored, views });

    // Sessions by curated id (row-id), users by the user.id the grid shows.
    const today = surface.colId === null
      ? seeded.sessionIds[surface.today] : seeded.names[surface.today];
    const yesterday = surface.colId === null
      ? seeded.sessionIds[surface.yesterday] : seeded.names[surface.yesterday];
    const both = [today, yesterday];
    const rows: Record<Option, string[]> = {
      Today: [today], Yesterday: [yesterday],
      '7D': both, '30D': both, '3M': both, '6M': both, '12M': both, Custom: [],
    };
    const requests = captureRequests(page, surface.listPath, seeded.projectId);

    await test.step(`open the project ${surface.noun} list`, async () => {
      await openDefaultList(page, `/dashboard/observe/${seeded.projectId}/${surface.route}`,
        surface.listPath, views[0].name);
    });
    for (const view of views) {
      await test.step(`${view.option}: open the saved view`, () => openListView(page, {
        view, dateKey: surface.dateKey, stored, requests,
        listPath: surface.listPath, colId: surface.colId, rows,
      }));
    }
    await test.step('storage: opening the views wrote nothing back', () =>
      expectStoredUnchanged(probe, views, "->'display'->'dateFilter'",
        (v) => ({ dateFilter: stored, dateOption: v.option })));
    await req.dispose();
  });
}
