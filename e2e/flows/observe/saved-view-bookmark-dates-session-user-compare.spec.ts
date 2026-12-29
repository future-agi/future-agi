import { test } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { SESSION_LIST_PATH, USER_LIST_PATH, bookmarkedPresets } from '../../lib/saved-view-dates';
import { runBookmarkDateTest } from './saved-view-bookmark-dates.parts';

// Split from saved-view-bookmark-dates-compare.spec.ts so OBS-E2E-047 runs on
// its own shard/worker.
for (const surface of [
  {
    id: 'OBS-E2E-045', noun: 'session' as const, kind: 'list' as const, path: 'sessions?tab=sessions',
    dateKey: 'sessionDateFilter', listPath: SESSION_LIST_PATH, colId: null, spot: { day: 'Yesterday', rolling: '3M' } as const,
  },
  {
    id: 'OBS-E2E-046', noun: 'user' as const, kind: 'list' as const, path: 'users?tab=users',
    dateKey: 'userDateFilter', listPath: USER_LIST_PATH, colId: 'user_id', spot: { day: 'Today', rolling: '6M' } as const,
  },
] as const) {
  const what = `${surface.noun} list`;
  const rowsClaim = `${surface.spot.day} lists only the ${surface.spot.day.toLowerCase()} ${surface.noun}, and ${surface.spot.rolling} exactly both`;
  test(`${surface.id}: a bookmarked ${what} link loads its preset date fresh, and a Custom range as bookmarked`, {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: surface.id, area: 'observe',
      userGoal: `A user who opens a ${what} bookmark made days ago with a preset date (Today, Yesterday, 7D…12M) sees that preset as of now, while a bookmark with a Custom range shows exactly that range`,
      steps: ['send one trace now and one yesterday at noon so a project auto-creates',
              `for ${bookmarkedPresets(surface.spot)}, open a ${what} link carrying that option with a range from ~400 days ago`,
              'open a stale Today link from another page, then go Back'],
      backendChecks: ['both traces have all their spans in ClickHouse spans (FINAL)',
                      `each preset link sends every ${surface.noun}-list request with the preset window as of now, never the bookmarked one, from the first request of the page load, and the URL date param is rewritten to it`,
                      rowsClaim,
                      'a Custom link keeps its range in the URL and sends it verbatim',
                      'the rewrite replaces the history entry: Back from the rewritten link returns to the previous page, not to the bookmarked dates'],
    }),
  }, ({ page, actor, probe }, testInfo) => runBookmarkDateTest(surface, { page, actor, probe }, testInfo));
}
