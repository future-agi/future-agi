import { replayIntegration } from "@sentry-internal/replay";
import {
  SENTRY_REPLAY_BLOCK_SELECTORS,
  sentryBeforeAddRecordingEvent,
} from "../sections/omega/embed/telemetry/sdk-guards";
import { filterReplayRecordingEvent } from "./saml-telemetry-urls";
import {
  INSIGHTS_REPLAY_BLOCK_SELECTOR,
  scrubInsightsRecordingEvent,
} from "./insights-telemetry";
import { dropOnExcludedPage } from "./sentry-replay-routes";

// Keep Replay behind its own import boundary, separate from startup monitoring.
// Mask text and media so no customer content (prompts, PII, uploads) streams to
// a third party. Omega frames are blocked, and nothing is recorded on the pages
// that hold them.
export function createSentryReplay() {
  return replayIntegration({
    // Meta events bypass beforeAddRecordingEvent in Sentry 9.28.1. Keep the
    // envelope readable for the fail-closed transport scrubber in main.jsx.
    useCompression: false,
    maskAllText: true,
    blockAllMedia: true,
    // Block both Omega-embedded frames and Insights page roots/portals.
    block: [...SENTRY_REPLAY_BLOCK_SELECTORS, INSIGHTS_REPLAY_BLOCK_SELECTOR],
    // Replay 9.28.1 index.js:6228–6234,6290: null skips buffering a Custom event.
    // rrweb Meta and DOM snapshots do not pass through this hook.
    // Excluded pages, blocked auth/SAML URLs, Insights scrubbing, then embed guard.
    beforeAddRecordingEvent: (event) => {
      if (dropOnExcludedPage(event) === null) return null;
      const filtered = filterReplayRecordingEvent(event);
      if (filtered === null) return null;
      const scrubbed = scrubInsightsRecordingEvent(filtered);
      return scrubbed ? sentryBeforeAddRecordingEvent(scrubbed) : null;
    },
  });
}
