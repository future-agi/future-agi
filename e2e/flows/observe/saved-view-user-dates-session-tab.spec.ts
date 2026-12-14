import { test } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { SESSION_LIST_PATH, bookmarkedPresets } from '../../lib/saved-view-dates';
import { runUserDetailDateTest } from './saved-view-user-dates.parts';

// Split from saved-view-user-dates-workspace-session.spec.ts so OBS-E2E-048
// and OBS-E2E-049 schedule onto separate shards/workers.
const spot = { day: 'Yesterday', rolling: '30D' } as const;

test("OBS-E2E-049: a user's session tab opens a preset date fresh from a bookmark or a saved view, and Custom as stored", {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-049', area: 'observe',
    userGoal: "A user who reopens one end user's session tab days later, from a bookmark or a saved view set to a preset date (Today, Yesterday, 7D…12M), sees that preset as of now, while Custom keeps its exact range",
    steps: ['send one trace now and one yesterday at noon from the same end user, so a project auto-creates',
            `for ${bookmarkedPresets(spot)}, open that user's session tab by a link carrying that option with a range from ~400 days ago`,
            'save one user-detail session view per preset and Custom, all storing that range',
            "open the user's session tab and click each saved view tab in turn"],
    backendChecks: ['both traces have all their spans in ClickHouse spans (FINAL)',
                    'each preset link and view sends every session-list request with the preset window as of now, never the stored one, and the URL date param is rewritten to it',
                    'Today lists only the today sessions, Yesterday only the yesterday sessions, and 7D–12M exactly both days',
                    'Custom links and views send and keep their stored range verbatim and list no session',
                    'opening the views writes nothing back: every tracer_saved_view row in PG still holds its stored range'],
  }),
}, ({ page, actor, probe }, testInfo) => runUserDetailDateTest({
  subTab: 'sessions', noun: 'session', listPath: SESSION_LIST_PATH,
  query: 'userTab=sessions', dateKey: 'sessionDateFilter', colId: null, spot,
}, { page, actor, probe }, testInfo));
