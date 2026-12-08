import { replayIntegration } from "@sentry-internal/replay";
import { scrubSamlRecordingEvent } from "./saml-telemetry-urls";
import {
  INSIGHTS_REPLAY_BLOCK_SELECTOR,
  scrubInsightsRecordingEvent,
} from "./insights-telemetry";
import { dropOnExcludedPage } from "./sentry-replay-routes";

// Keep Replay behind its own import boundary, separate from startup monitoring.
export function createSentryReplay() {
  return replayIntegration({
    maskAllText: true,
    blockAllMedia: true,
    // Insights page roots and their portals carry this attribute.
    block: [INSIGHTS_REPLAY_BLOCK_SELECTOR],
    // Nothing is recorded on Insights or sign-in protocol pages; elsewhere the
    // SAML projection runs first, then the Insights one.
    beforeAddRecordingEvent: (event) => {
      const kept = dropOnExcludedPage(event);
      return kept === null
        ? null
        : scrubInsightsRecordingEvent(scrubSamlRecordingEvent(kept));
    },
  });
}
