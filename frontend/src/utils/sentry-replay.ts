import { replayIntegration } from "@sentry-internal/replay";
import { filterReplayRecordingEvent } from "./saml-telemetry-urls";
import {
  INSIGHTS_REPLAY_BLOCK_SELECTOR,
  scrubInsightsRecordingEvent,
} from "./insights-telemetry";
import { dropOnExcludedPage } from "./sentry-replay-routes";
import {
  isSensitiveReplayPath,
  NO_REPLAY_SELECTORS,
} from "./sessionReplayPolicy";

// Keep Replay behind its own import boundary, separate from startup monitoring.
export function createSentryReplay() {
  return replayIntegration({
    maskAllText: true,
    blockAllMedia: true,
    // Insights page roots and their portals carry this attribute. Elements
    // marked for no replay (the webhook settings page and its portalled
    // dialogs) are blocked too, which does not depend on the route at the
    // moment an event is added.
    block: [...new Set([...NO_REPLAY_SELECTORS, INSIGHTS_REPLAY_BLOCK_SELECTOR])],
    // Replay 9.28.1 index.js:6228–6234,6290: null skips buffering a Custom event.
    // rrweb Meta and DOM snapshots do not pass through this hook, so Replay is
    // stopped on Insights and sign-in pages (sentry-replay-routes.js), and a
    // segment that saw one of those pages is dropped whole before it is sent
    // (insights-telemetry.js and saml-telemetry-urls.js event processors);
    // this drops the Custom events made there before Replay stops.
    beforeAddRecordingEvent: (event) => {
      // Recording events passed to this hook while a sensitive route (one that
      // shows a signing secret) is open are dropped; recording resumes after
      // SPA navigation away from it.
      if (
        typeof window !== "undefined" &&
        isSensitiveReplayPath(window.location.pathname)
      ) {
        return null;
      }
      if (dropOnExcludedPage(event) === null) return null;
      const kept = filterReplayRecordingEvent(event);
      return kept === null ? null : scrubInsightsRecordingEvent(kept);
    },
  });
}
