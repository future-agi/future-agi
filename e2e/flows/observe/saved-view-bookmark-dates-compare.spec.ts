import { test } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { TRACE_GRAPH_PATH, bookmarkedPresets } from '../../lib/saved-view-dates';
import { runBookmarkDateTest } from './saved-view-bookmark-dates.parts';

// Split from saved-view-bookmark-dates-session-user-compare.spec.ts so
// OBS-E2E-047 schedules onto its own shard/worker.
const spot = { day: 'Yesterday', rolling: '12M' } as const;

test('OBS-E2E-047: a bookmarked compare date link loads its preset date fresh, and a Custom range as bookmarked', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-047', area: 'observe',
    userGoal: 'A user who opens a compare date bookmark made days ago with a preset date (Today, Yesterday, 7D…12M) sees that preset as of now, while a bookmark with a Custom range shows exactly that range',
    steps: ['send one trace now and one yesterday at noon so a project auto-creates',
            `for ${bookmarkedPresets(spot)}, open a compare date link carrying that option with a range from ~400 days ago`,
            'open a stale Today link from another page, then go Back'],
    backendChecks: ['both traces have all their spans in ClickHouse spans (FINAL)',
                    'each preset link sends the compare graph request with the preset window as of now, never the bookmarked one, from the first request of the page load, and the URL compare date param is rewritten to it',
                    'a Custom link keeps its range in the URL and sends it verbatim',
                    'the rewrite replaces the history entry: Back from the rewritten link returns to the previous page, not to the bookmarked dates'],
  }),
}, ({ page, actor, probe }, testInfo) => runBookmarkDateTest({
  noun: 'compare', kind: 'compare',
  path: 'llm-tracing?tab=traces&selectedTab=trace&showCompare=true',
  dateKey: 'compareTraceDateFilter', listPath: TRACE_GRAPH_PATH, colId: null, spot,
}, { page, actor, probe }, testInfo));
