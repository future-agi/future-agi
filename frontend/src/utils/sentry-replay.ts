import { replayIntegration } from "@sentry-internal/replay";
import { filterReplayRecordingEvent } from "./saml-telemetry-urls";
import {
  INSIGHTS_REPLAY_BLOCK_SELECTOR,
  scrubInsightsRecordingEvent,
} from "./insights-telemetry";
import { dropOnExcludedPage } from "./sentry-replay-routes";
import { REPLAY_BLOCK_LINKS_SELECTOR } from "./replay-block";

// Keep Replay behind its own import boundary, separate from startup monitoring.
export function createSentryReplay() {
  return replayIntegration({
    maskAllText: true,
    blockAllMedia: true,
    // Insights page roots and their portals carry the first selector's
    // attribute, as do elements that show a one-time or personal link
    // (replay-block.js). The second matches the links PDF.js writes into the
    // document preview.
    block: [INSIGHTS_REPLAY_BLOCK_SELECTOR, REPLAY_BLOCK_LINKS_SELECTOR],
    // Replay 9.28.1 index.js:6228–6234,6290: null skips buffering a Custom event.
    // rrweb Meta and DOM snapshots do not pass through this hook, so Replay is
    // stopped on Insights and sign-in pages (sentry-replay-routes.js), and a
    // segment that saw one of those pages is dropped whole before it is sent
    // (insights-telemetry.js and saml-telemetry-urls.js event processors);
    // this drops the Custom events made there before Replay stops.
    beforeAddRecordingEvent: (event) => {
      if (dropOnExcludedPage(event) === null) return null;
      const kept = filterReplayRecordingEvent(event);
      return kept === null ? null : scrubInsightsRecordingEvent(kept);
    },
  });
}
