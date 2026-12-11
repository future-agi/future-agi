import { request, type Page, type TestInfo } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import type { TestActor } from '../../lib/provisioning';
import type { StateProbe } from '../../lib/state-probe';
import {
  UI_READY,
  type Option,
  bookmarkOptions,
  bookmark,
  staleRange,
  toIso,
  presetWindows,
  requestWindow,
  captureRequests,
  urlDateFilter,
  readRows,
  seedTwoDays,
  attachSeeded,
} from '../../lib/saved-view-dates';

export type BookmarkSurfaceSpec = {
  noun: 'trace' | 'span' | 'session' | 'user' | 'compare';
  kind: 'list' | 'compare';
  path: string;
  dateKey: string;
  listPath: string;
  colId: string | null;
  spot: { day: 'Today' | 'Yesterday'; rolling: '7D' | '30D' | '3M' | '6M' | '12M' } | null;
};

export async function runBookmarkDateTest(
  surface: BookmarkSurfaceSpec,
  { page, actor, probe }: { page: Page; actor: TestActor; probe: StateProbe },
  testInfo: TestInfo,
) {
  // SPAN_VISIBLE (15s) + up to 8 page loads and the Back step, each bounded
  // by UI_READY (10 × 60s = 600s), past the 120s default; the rest is headroom.
  test.setTimeout(700_000);
  const req = await request.newContext();
  try {
    const linked = bookmarkOptions(surface.spot);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const stored = staleRange(400);
    // Compare links also carry a Custom primary range, older and distinct, so
    // a graph request with the bookmarked compare window can only be compare.
    const primary = staleRange(500);
    const seeded = await test.step('seed a trace now and one yesterday at noon',
      () => seedTwoDays(actor, probe, req, suffix));
    await attachSeeded(testInfo, { ...seeded, stored, primary });

    const n = seeded.names;
    const pick: Record<string, [string[], string[]]> = {
      trace: [[n.todayRoot], [n.yesterdayRoot]],
      span: [[n.todayRoot, n.todayChild], [n.yesterdayRoot, n.yesterdayChild]],
      session: [[seeded.sessionIds.today], [seeded.sessionIds.yesterday]],
      user: [[n.todayUser], [n.yesterdayUser]],
      compare: [[], []],
    };
    const [today, yesterday] = pick[surface.noun];
    const both = [...today, ...yesterday];
    const rows: Record<Option, string[]> = {
      Today: today, Yesterday: yesterday,
      '7D': both, '30D': both, '3M': both, '6M': both, '12M': both, Custom: [],
    };
    const base = `/dashboard/observe/${seeded.projectId}/${surface.path}`;
    const linkFor = (option: Option, range = stored) => bookmark(base, {
      ...(surface.kind === 'compare'
        ? { primaryTraceDateFilter: { dateFilter: primary, dateOption: 'Custom' } } : {}),
      [surface.dateKey]: { dateFilter: range, dateOption: option },
    });
    const requests = captureRequests(page, surface.listPath, seeded.projectId);
    const sent = () => requests.map(requestWindow);

    for (const option of linked) {
      await test.step(`${option}: open the bookmarked link`, async () => {
        const before = await presetWindows(page);
        requests.length = 0;
        const firstLoad = page.waitForResponse((r) =>
          new URL(r.url()).pathname === surface.listPath && r.request().method() !== 'OPTIONS',
          { timeout: UI_READY });
        await page.goto(linkFor(option), { waitUntil: 'domcontentloaded' });
        await firstLoad;

        if (option === 'Custom') {
          expect(urlDateFilter(page, surface.dateKey))
            .toEqual({ dateFilter: stored, dateOption: 'Custom' });
          await expect.poll(sent, { timeout: UI_READY }).toContainEqual(toIso(stored));
          if (surface.kind === 'list') {
            for (const w of sent()) expect(w).toEqual(toIso(stored));
            const resumes = { clicks: 0 };
            await expect.poll(() => readRows(page, surface.colId, () => true, resumes), { timeout: UI_READY })
              .toEqual([]);
          }
          return;
        }

        await expect.poll(() => urlDateFilter(page, surface.dateKey), { timeout: UI_READY })
          .not.toEqual({ dateFilter: stored, dateOption: option });
        const after = await presetWindows(page);
        const candidates = [before[option], after[option]];
        expect(candidates.map((w) => ({ dateFilter: w.local, dateOption: option })),
          `URL date filter for ${option}`).toContainEqual(urlDateFilter(page, surface.dateKey));
        if (surface.kind === 'compare') {
          await expect.poll(
            () => candidates.some((w) => sent().some((x) => JSON.stringify(x) === JSON.stringify(w.iso))),
            { timeout: UI_READY }).toBe(true);
          expect(sent(), `no graph request with the bookmarked compare window for ${option}`)
            .not.toContainEqual(toIso(stored));
          return;
        }
        // Every request since navigation began, so a first fetch on the
        // bookmarked dates would be caught here.
        expect(requests.length).toBeGreaterThan(0);
        for (const w of sent()) {
          expect(candidates.map((c) => c.iso), `request window for ${option}`).toContainEqual(w);
        }
        const resumes = { clicks: 0 };
        await expect.poll(() => readRows(page, surface.colId, () => true, resumes), { timeout: UI_READY })
          .toEqual([...rows[option]].sort());
      });
    }

    await test.step('Back from a rewritten bookmark skips the bookmarked dates', async () => {
      const previous = `/dashboard/observe/${seeded.projectId}/llm-tracing?tab=traces`;
      await page.goto(previous, { waitUntil: 'domcontentloaded' });
      await page.goto(linkFor('Today'), { waitUntil: 'domcontentloaded' });
      await expect.poll(() => urlDateFilter(page, surface.dateKey)?.dateFilter, { timeout: UI_READY })
        .not.toEqual(stored);
      await page.goBack({ waitUntil: 'domcontentloaded' });
      await expect(page).toHaveURL((url) => url.searchParams.get('tab') === 'traces'
        && url.searchParams.get(surface.dateKey) === null, { timeout: UI_READY });
    });
  } finally {
    await req.dispose();
  }
}
