import { replayIntegration } from "@sentry-internal/replay";
import { scrubSamlRecordingEvent } from "./saml-telemetry-urls";
import {
  isSensitiveReplayPath,
  NO_REPLAY_SELECTORS,
} from "./sessionReplayPolicy";

// Recording events passed to this hook while a sensitive route is open are
// dropped; recording resumes after SPA navigation away from it. Which event
// kinds reach the hook depends on the SDK, so the page and its portalled
// dialogs are also blocked element by element (the `block` selectors below),
// which does not depend on the route at the moment an event is added.
export function filterReplayRecordingEvent<T>(event: T): T | null {
  if (
    typeof window !== "undefined" &&
    isSensitiveReplayPath(window.location.pathname)
  ) {
    return null;
  }
  return scrubSamlRecordingEvent(event);
}

// Keep Replay behind its own import boundary, separate from startup monitoring.
export function createSentryReplay() {
  return replayIntegration({
    maskAllText: true,
    blockAllMedia: true,
    block: NO_REPLAY_SELECTORS,
    beforeAddRecordingEvent: filterReplayRecordingEvent,
  });
}
