import { replayIntegration } from "@sentry-internal/replay";
import { scrubSamlRecordingEvent } from "./saml-telemetry-urls";
import {
  INSIGHTS_REPLAY_BLOCK_SELECTOR,
  scrubInsightsRecordingEvent,
} from "./insights-telemetry";

// Keep Replay behind its own import boundary, separate from startup monitoring.
export function createSentryReplay() {
  return replayIntegration({
    maskAllText: true,
    blockAllMedia: true,
    // Insights page roots and their portals carry this attribute.
    block: [INSIGHTS_REPLAY_BLOCK_SELECTOR],
    // The SAML projection first, then the Insights one.
    beforeAddRecordingEvent: (event) =>
      scrubInsightsRecordingEvent(scrubSamlRecordingEvent(event)),
  });
}
