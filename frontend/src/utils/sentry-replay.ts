import { replayIntegration } from "@sentry-internal/replay";
import { filterReplayRecordingEvent } from "./saml-telemetry-urls";

// Keep Replay behind its own import boundary, separate from startup monitoring.
export function createSentryReplay() {
  return replayIntegration({
    maskAllText: true,
    blockAllMedia: true,
    // Replay 9.28.1 index.js:6228–6234,6290: null skips buffering a Custom event.
    // rrweb Meta and DOM snapshots do not pass through this hook.
    beforeAddRecordingEvent: filterReplayRecordingEvent,
  });
}
