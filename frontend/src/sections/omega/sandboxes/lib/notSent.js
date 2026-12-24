import { onlineManager } from "@tanstack/react-query";

/** Each request needs a key of its own first. These say that none came. */
const NO_KEY = new Set([
  "session_exchange_unavailable",
  "invalid_session_exchange_response",
]);

/** The request never left the browser, so it can't have changed anything. */
export const wasNotSent = (error) =>
  NO_KEY.has(error?.code) && !error.leftBefore;

/** The first send had left already; only the second one got no key. */
export function leftBefore(error) {
  if (NO_KEY.has(error?.code)) error.leftBefore = true;
  return error;
}

const isOffline = () => !onlineManager.isOnline();

export const NO_CONNECTION =
  "Your browser has no connection, so nothing was sent. Try again when it is back.";

/** The failure of an action, in the words that fit a browser that is offline. */
export function sayWhenOffline(error) {
  if (wasNotSent(error) && error.status == null && isOffline())
    error.message = NO_CONNECTION;
  return error;
}

/** Asked again, this action would wait and then start later by itself. */
export const wouldWait = (error) => wasNotSent(error) && isOffline();
