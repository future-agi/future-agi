import { test } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { TRACE_LIST_PATH, bookmarkedPresets } from '../../lib/saved-view-dates';
import { runBookmarkDateTest } from './saved-view-bookmark-dates.parts';

// Split from saved-view-bookmark-dates-span.spec.ts so OBS-E2E-043 and
// OBS-E2E-044 schedule onto separate shards/workers.
test('OBS-E2E-043: a bookmarked trace list link loads its preset date fresh, and a Custom range as bookmarked', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-043', area: 'observe',
    userGoal: 'A user who opens a trace list bookmark made days ago with a preset date (Today, Yesterday, 7D…12M) sees that preset as of now, while a bookmark with a Custom range shows exactly that range',
    steps: ['send one trace now and one yesterday at noon so a project auto-creates',
            `for ${bookmarkedPresets(null)}, open a trace list link carrying that option with a range from ~400 days ago`,
            'open a stale Today link from another page, then go Back'],
    backendChecks: ['both traces have all their spans in ClickHouse spans (FINAL)',
                    'each preset link sends every trace-list request with the preset window as of now, never the bookmarked one, from the first request of the page load, and the URL date param is rewritten to it',
                    'Today lists only the today trace, Yesterday only the yesterday trace, and 7D–12M exactly both',
                    'a Custom link keeps its range in the URL and sends it verbatim',
                    'the rewrite replaces the history entry: Back from the rewritten link returns to the previous page, not to the bookmarked dates'],
  }),
}, ({ page, actor, probe }, testInfo) => runBookmarkDateTest({
  noun: 'trace', kind: 'list', path: 'llm-tracing?tab=traces&selectedTab=trace',
  dateKey: 'primaryTraceDateFilter', listPath: TRACE_LIST_PATH, colId: 'trace_name', spot: null,
}, { page, actor, probe }, testInfo));
