import { request, type Page, type TestInfo } from '@playwright/test';
import { test } from '../../lib/fixtures';
import type { TestActor } from '../../lib/provisioning';
import type { StateProbe } from '../../lib/state-probe';
import {
  type Option,
  bookmarkOptions,
  bookmark,
  staleRange,
  captureRequests,
  seedTwoDays,
  createViews,
  expectStoredUnchanged,
  openDefaultList,
  openListView,
  openBookmark,
  attachSeeded,
} from '../../lib/saved-view-dates';

export type UserDetailTabSpec = {
  subTab: 'traces' | 'spans' | 'sessions';
  noun: string;
  listPath: string;
  query: string;
  dateKey: string;
  colId: string | null;
  spot: { day: 'Today' | 'Yesterday'; rolling: '7D' | '30D' | '3M' | '6M' | '12M' };
};

export async function runUserDetailDateTest(
  sub: UserDetailTabSpec,
  { page, actor, probe }: { page: Page; actor: TestActor; probe: StateProbe },
  testInfo: TestInfo,
) {
  // Same budget as OBS-E2E-048: SPAN_VISIBLE + 12 × UI_READY + headroom.
  test.setTimeout(1_100_000);
  const req = await request.newContext();
  try {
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
  } finally {
    await req.dispose();
  }
}
