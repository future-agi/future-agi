import * as Sentry from "@sentry/react";
import { isReplayExcludedPath } from "./insights-telemetry";

// The one list of pages Sentry Replay does not record lives with the segment
// drop in insights-telemetry.js.
export { isReplayExcludedPath };

function currentPathname() {
  return window.location.pathname;
}

/**
 * Replay's recording filter, ahead of the URL scrubbers: while an excluded page
 * is open, every recording event is dropped (returning null drops the event).
 * If the page cannot be read, the event is dropped too.
 */
export function dropOnExcludedPage(event, pathname = currentPathname) {
  try {
    return isReplayExcludedPath(pathname()) ? null : event;
  } catch {
    return null;
  }
}

function replayIntegration() {
  return Sentry.getClient()?.getIntegrationByName?.("Replay");
}

let stoppedHere = false;
let stopping = Promise.resolve();

/**
 * Stops Replay when an excluded page opens, and starts it again in buffer mode
 * (kept only when an error happens) once the page is left. Only a replay this
 * rule stopped is started again, and only after its stop has finished and the
 * page open by then is still not excluded. Returns a promise that settles
 * when that restart, if any, has been decided.
 */
export function applyReplayRouteRule(location, replay = replayIntegration()) {
  if (!replay) return Promise.resolve();
  try {
    if (isReplayExcludedPath(location)) {
      if (!stoppedHere) {
        stoppedHere = true;
        // Each stop runs after the one before it has finished.
        stopping = stopping.then(() => replay.stop()).catch(() => {});
      }
      return stopping;
    }
    if (stoppedHere) {
      stoppedHere = false;
      const awaited = stopping;
      return awaited.then(() => {
        // A later visit to an excluded page queued another stop: its own
        // leave decides the restart, after that stop.
        if (stoppedHere || stopping !== awaited) return;
        try {
          replay.startBuffering();
        } catch {
          // Leave Replay stopped; the recording filter still applies.
        }
      });
    }
  } catch {
    // Leave Replay as it is; the recording filter still drops excluded pages.
  }
  return Promise.resolve();
}

/** Test hook: forget which replay this rule stopped. */
export function resetReplayRouteRule() {
  stoppedHere = false;
  stopping = Promise.resolve();
}
