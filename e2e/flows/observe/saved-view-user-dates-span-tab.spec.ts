import { test } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { SPAN_LIST_PATH, bookmarkedPresets } from '../../lib/saved-view-dates';
import { runUserDetailDateTest } from './saved-view-user-dates.parts';

// Split from saved-view-user-dates-trace-span-tabs.spec.ts so OBS-E2E-050 and
// OBS-E2E-051 schedule onto separate shards/workers.
const spot = { day: 'Yesterday', rolling: '6M' } as const;

test("OBS-E2E-051: a user's span tab opens a preset date fresh from a bookmark or a saved view, and Custom as stored", {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-051', area: 'observe',
    userGoal: "A user who reopens one end user's span tab days later, from a bookmark or a saved view set to a preset date (Today, Yesterday, 7D…12M), sees that preset as of now, while Custom keeps its exact range",
    steps: ['send one trace now and one yesterday at noon from the same end user, so a project auto-creates',
            `for ${bookmarkedPresets(spot)}, open that user's span tab by a link carrying that option with a range from ~400 days ago`,
            'save one user-detail span view per preset and Custom, all storing that range',
            "open the user's span tab and click each saved view tab in turn"],
    backendChecks: ['both traces have all their spans in ClickHouse spans (FINAL)',
                    'each preset link and view sends every span-list request with the preset window as of now, never the stored one, and the URL date param is rewritten to it',
                    'Today lists only the today spans, Yesterday only the yesterday spans, and 7D–12M exactly both days',
                    'Custom links and views send and keep their stored range verbatim and list no span',
                    'opening the views writes nothing back: every tracer_saved_view row in PG still holds its stored range'],
  }),
}, ({ page, actor, probe }, testInfo) => runUserDetailDateTest({
  subTab: 'spans', noun: 'span', listPath: SPAN_LIST_PATH,
  query: 'userTab=traces&selectedTab=spans', dateKey: 'primarySpanDateFilter', colId: 'span_name', spot,
}, { page, actor, probe }, testInfo));
