import { test } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { TRACE_LIST_PATH, bookmarkedPresets } from '../../lib/saved-view-dates';
import { runUserDetailDateTest } from './saved-view-user-dates.parts';

// Split from saved-view-user-dates-span-tab.spec.ts so OBS-E2E-050 and
// OBS-E2E-051 schedule onto separate shards/workers.
const spot = { day: 'Today', rolling: '3M' } as const;

test("OBS-E2E-050: a user's trace tab opens a preset date fresh from a bookmark or a saved view, and Custom as stored", {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-050', area: 'observe',
    userGoal: "A user who reopens one end user's trace tab days later, from a bookmark or a saved view set to a preset date (Today, Yesterday, 7D…12M), sees that preset as of now, while Custom keeps its exact range",
    steps: ['send one trace now and one yesterday at noon from the same end user, so a project auto-creates',
            `for ${bookmarkedPresets(spot)}, open that user's trace tab by a link carrying that option with a range from ~400 days ago`,
            'save one user-detail trace view per preset and Custom, all storing that range',
            "open the user's trace tab and click each saved view tab in turn"],
    backendChecks: ['both traces have all their spans in ClickHouse spans (FINAL)',
                    'each preset link and view sends every trace-list request with the preset window as of now, never the stored one, and the URL date param is rewritten to it',
                    'Today lists only the today traces, Yesterday only the yesterday traces, and 7D–12M exactly both days',
                    'Custom links and views send and keep their stored range verbatim and list no trace',
                    'opening the views writes nothing back: every tracer_saved_view row in PG still holds its stored range'],
  }),
}, ({ page, actor, probe }, testInfo) => runUserDetailDateTest({
  subTab: 'traces', noun: 'trace', listPath: TRACE_LIST_PATH,
  query: 'userTab=traces&selectedTab=trace', dateKey: 'primaryTraceDateFilter', colId: 'trace_name', spot,
}, { page, actor, probe }, testInfo));
