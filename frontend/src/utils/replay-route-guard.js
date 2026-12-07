import { useLayoutEffect } from "react";
import { useLocation } from "react-router-dom";
import * as Sentry from "@sentry/react";
import {
  hasFreeTextQuery,
  isCredentialUrl,
  reduceTelemetryUrl,
} from "./saml-telemetry-urls";

// The classifier (credential paths, return parameters, sign-in token
// parameters) lives with the event scrub in saml-telemetry-urls.js, which
// also uses it for page URLs in events.
export { isCredentialUrl };

// Kept for callers that pass only a path; any page URL is accepted.
export const isCredentialPath = isCredentialUrl;

// A page URL the telemetry URL rule would change (reduceTelemetryUrl): a URL
// in a query or fragment value or segment, in any encoding the rule decodes
// (a link opened from ?file=<an encoded signed URL>), or in the path. It is
// the test needsReplayBlock (replay-block.js) applies to a same-origin link,
// so a link blocked for it opens on a held page. A URL the rule cannot read
// counts as well.
const carriesReducedUrl = (url) => {
  try {
    return reduceTelemetryUrl(url) !== url;
  } catch {
    return true;
  }
};

/**
 * True for a page URL Replay must not record: a credential URL
 * (isCredentialUrl), one whose query or fragment holds free text a user
 * typed (PAGE_FREE_TEXT_QUERY_KEYS, e.g. the Skills ?search=, also inside a
 * return parameter: hasFreeTextQuery), or one whose query, fragment or path
 * holds another URL the telemetry rule reduces, written as it is or encoded
 * (?file=<an encoded signed URL>: carriesReducedUrl). Replay's Meta event
 * writes window.location.href as it is on every full snapshot and never
 * passes through beforeAddRecordingEvent (@sentry-internal/replay 9.28.1
 * applies that hook to custom events only, and no other option reaches the
 * Meta event), so such text cannot be removed from it; Replay is held
 * (stopped, or its start deferred) while such a URL is shown and resumes
 * when it is gone. The address itself is not changed (the Skills page reads
 * ?search=).
 */
export const isReplayHeldUrl = (url) =>
  isCredentialUrl(url) || hasFreeTextQuery(url) || carriesReducedUrl(url);

// `location.href` parsed; null without an href or when it does not parse.
const parsedHref = (location) => {
  if (typeof location?.href !== "string") return null;
  try {
    return new URL(location.href);
  } catch {
    return null;
  }
};

// Path, query and fragment of a location: from its fields (the router's
// location, window.location), else from its href.
const locationUrl = (location) => {
  if (typeof location?.pathname !== "string") {
    const url = parsedHref(location);
    if (url) return url.pathname + url.search + url.hash;
  }
  return `${location?.pathname || ""}${location?.search || ""}${location?.hash || ""}`;
};

// A location whose address carries a user name or password (a page opened
// through https://user:pass@host/): Replay's Meta event records
// window.location.href as it is, so Replay does not start there. A browser
// Location object has no username or password fields (only URL objects do),
// so they are read from its href, parsed. An href that does not parse
// counts when its authority holds an "@".
const hasUserinfo = (location) => {
  if (typeof location?.href !== "string") return false;
  const url = parsedHref(location);
  if (!url) return /^[a-z][a-z0-9+.-]*:\/\/[^/?#]*@/i.test(location.href);
  return Boolean(url.username || url.password);
};

/**
 * True for a location Replay must not record: its href carries a user name
 * or password, or its path, query and fragment are a held URL
 * (isReplayHeldUrl). main.jsx checks window.location before starting Replay.
 */
export const isCredentialLocation = (location) =>
  hasUserinfo(location) || isReplayHeldUrl(locationUrl(location));

const replayIntegration = () =>
  Sentry.getClient()?.getIntegrationByName?.("Replay");

// Shared by the history hooks and the route guard: the mode stopped by one
// is restarted by the other once the app leaves the credential page.
const routeState = {
  stoppedMode: undefined,
  deferredStart: undefined,
  pendingStop: undefined,
  restartReplay: undefined,
};

export function resetReplayRouteState() {
  routeState.stoppedMode = undefined;
  routeState.deferredStart = undefined;
  routeState.pendingStop = undefined;
  routeState.restartReplay = undefined;
}

// The address bar's URL, read when a pending stop settles.
const liveUrl = () =>
  typeof window === "undefined" ? "" : locationUrl(window.location);

const restart = (mode, replay) => {
  if (mode === "session") replay.start();
  else if (mode === "buffer") replay.startBuffering();
};

// Runs when the stop() promise in `stopped` settles. A restart requested
// while it was pending (state.restartReplay) runs now, once, and only if the
// address is still an ordinary page; otherwise the stopped mode is kept for
// the route guard's next ordinary page.
function settleStop(state, stopped) {
  if (state.pendingStop !== stopped) return;
  state.pendingStop = undefined;
  const replay = state.restartReplay;
  state.restartReplay = undefined;
  if (!replay || !state.stoppedMode || isReplayHeldUrl(liveUrl())) return;
  const mode = state.stoppedMode;
  state.stoppedMode = undefined;
  try {
    restart(mode, replay);
  } catch {
    // Replay is optional; a failing integration must not break the page.
  }
}

/**
 * Registers `start` to run once, on the first move to a page URL without a
 * credential. Used when the app first loads on a credential URL, so Replay
 * starts (in its configured sampling) after that page instead of never.
 * Passing undefined clears it.
 */
export function deferReplayStart(start) {
  routeState.deferredStart = typeof start === "function" ? start : undefined;
}

/**
 * Applies one location change to the Replay integration.
 * `state.stoppedMode` remembers the recording mode ("session" or "buffer")
 * that was active when this guard stopped Replay, so leaving the credential
 * page restarts the same mode, and only if Replay had been running.
 *
 * stop() turns the recorder off synchronously, before its first await; its
 * promise covers the final flush (an upload in session mode). In
 * @sentry-internal/replay 9.28.1, when that flush ends stop() destroys the
 * event buffer the integration holds at that moment and clears its session,
 * so a start() made in between would lose everything it records. The
 * pending stop is kept in `state.pendingStop`; a return to an ordinary page
 * while it is pending only requests the restart (`state.restartReplay`,
 * one per stop however often it is requested), which settleStop runs after
 * the stop settles, if the address is still an ordinary page. A move to a
 * credential URL in between withdraws the request.
 */
export function applyReplayRoute(state, url, replay) {
  if (isReplayHeldUrl(url)) {
    state.restartReplay = undefined;
    if (state.stoppedMode || !replay) return;
    // Without getRecordingMode the state is unknown: stop anyway, and do not
    // restart on leaving.
    const mode =
      typeof replay.getRecordingMode === "function"
        ? replay.getRecordingMode()
        : "unknown";
    if (mode !== "session" && mode !== "buffer" && mode !== "unknown") return;
    const stopped = replay.stop();
    state.stoppedMode = mode;
    if (typeof stopped?.then === "function") {
      state.pendingStop = stopped;
      const settle = () => settleStop(state, stopped);
      Promise.resolve(stopped).then(settle, settle);
    }
    return;
  }
  const deferred = state.deferredStart;
  if (deferred) {
    state.deferredStart = undefined;
    deferred();
  }
  const mode = state.stoppedMode;
  if (!mode) return;
  if (!replay) {
    state.stoppedMode = undefined;
    return;
  }
  if (state.pendingStop) {
    state.restartReplay = replay;
    return;
  }
  state.stoppedMode = undefined;
  restart(mode, replay);
}

// Stops Replay for a held URL (isReplayHeldUrl: a credential URL, or free
// text in the query); other URLs are left to the route guard, which restarts
// Replay once the new page is committed.
function stopForUrl(url) {
  try {
    if (isReplayHeldUrl(url)) {
      applyReplayRoute(routeState, url, replayIntegration());
    }
  } catch {
    // Replay is optional; a failing integration must not break navigation.
  }
}

const popStateWindows = new WeakSet();
const historyWindows = new WeakSet();

/**
 * Stops Replay when a popstate (back/forward, fragment change) lands on a
 * credential URL. Call once, before Sentry.init.
 *
 * The browser reports a popstate only after it has written the new URL, so
 * this acts on the event, not before the change. The listener is registered
 * before Sentry's and in the capture phase, ahead of the popstate handling
 * of Sentry, Replay and the router, so Replay is stopped before any of them
 * handles the event (a paused session would otherwise resume there and take
 * a checkout with the new URL).
 *
 * Returns a function that removes the listener.
 */
export function installReplayPopStateGuard(
  win = typeof window === "undefined" ? undefined : window,
) {
  if (typeof win?.addEventListener !== "function" || popStateWindows.has(win)) {
    return () => {};
  }
  popStateWindows.add(win);
  const onPopState = () => stopForUrl(locationUrl(win.location));
  win.addEventListener("popstate", onPopState, true);
  return () => {
    win.removeEventListener("popstate", onPopState, true);
    popStateWindows.delete(win);
  };
}

/**
 * Stops Replay before history.pushState or history.replaceState moves the
 * app to a credential URL: the target URL is classified and Replay stopped
 * synchronously, before the browser applies the change.
 *
 * Call once, after Sentry.init and before Replay is added, so this wrapper
 * sits outside the one Sentry installs on these methods. Sentry's history
 * handlers receive the target URL and run before the method it wraps;
 * outside them, Replay is already stopped when they run and records nothing
 * of the move.
 *
 * Returns a function that restores the methods.
 */
export function installReplayHistoryGuard(
  win = typeof window === "undefined" ? undefined : window,
) {
  const history = win?.history;
  if (!history || historyWindows.has(win)) return () => {};
  historyWindows.add(win);

  const wrap = (name) => {
    const original = history[name];
    if (typeof original !== "function") return () => {};
    const wrapped = function replayHistoryGuard(...args) {
      // Without a URL argument the URL does not change.
      if (args.length > 2 && args[2] !== undefined && args[2] !== null) {
        let target;
        try {
          const next = new URL(String(args[2]), win.location.href);
          target = next.pathname + next.search + next.hash;
        } catch {
          // The browser rejects the same URL; nothing changes.
        }
        if (target !== undefined) stopForUrl(target);
      }
      return original.apply(this, args);
    };
    history[name] = wrapped;
    return () => {
      if (history[name] === wrapped) history[name] = original;
    };
  };

  const restorePush = wrap("pushState");
  const restoreReplace = wrap("replaceState");
  return () => {
    restorePush();
    restoreReplace();
    historyWindows.delete(win);
  };
}

/**
 * Stops Replay while the app shows a credential page and restarts it in the
 * same mode afterwards; also runs a Replay start deferred by
 * deferReplayStart. Must be used inside the router.
 *
 * In-app moves are stopped earlier: pushState/replaceState before the URL
 * changes (installReplayHistoryGuard), popstate as the first listener
 * (installReplayPopStateGuard). This effect is the restart point and the
 * backstop for anything those hooks do not see. A layout effect runs
 * synchronously in React's commit, right after the new page's DOM is
 * written and before the browser regains control, so it acts before rrweb
 * can take a checkout of the new page in response to a later callback,
 * timer or input event.
 *
 * What remains: a popstate is reported after the browser has written the new
 * URL, so that hook acts on the event rather than before the change; nothing
 * that listens for popstate runs before it. A URL change made outside the
 * History API is a full page load and goes through the start check instead.
 */
export function useReplayRouteGuard() {
  const { pathname, search, hash } = useLocation();
  useLayoutEffect(() => {
    try {
      applyReplayRoute(
        routeState,
        `${pathname}${search}${hash}`,
        replayIntegration(),
      );
    } catch {
      // Replay is optional; a failing integration must not break navigation.
    }
  }, [pathname, search, hash]);
}
