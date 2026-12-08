import * as Sentry from "@sentry/react";
import { isInsightsPage } from "./insights-telemetry";
import { isSamlCallbackPath } from "./saml-telemetry-urls";

/**
 * Pages where Sentry Replay records nothing at all: Insights pages, which show
 * text from the customer's own traces, and the sign-in protocol paths. This is
 * the one list used by the route guard and by the recording filter below.
 * PostHog keeps its own replay settings.
 */
export function isReplayExcludedPath(location) {
  const raw =
    typeof location === "string" ? location : location?.pathname ?? null;
  if (typeof raw !== "string") return false;
  const pathname = raw.split(/[?#]/, 1)[0].toLowerCase();
  return isInsightsPage(pathname) || isSamlCallbackPath(pathname);
}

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
        stopping = Promise.resolve(replay.stop()).catch(() => {});
      }
    } else if (stoppedHere) {
      stoppedHere = false;
      return stopping.then(() => {
        if (!stoppedHere) replay.startBuffering();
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
