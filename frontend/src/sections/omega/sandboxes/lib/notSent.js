import { onlineManager } from "@tanstack/react-query";

/** Each request needs a key of its own first. These say that none came. */
const NO_KEY = new Set([
  "session_exchange_unavailable",
  "invalid_session_exchange_response",
]);

/** No key came, or it was refused: the request of this key was not sent. */
const KEY_FAILED = new Set([
  ...NO_KEY,
  "session_exchange_throttled",
  "session_exchange_refused",
  "session_ended",
  "omega_reauthentication_required",
]);

/** The request never left the browser, so it can't have changed anything. */
export const wasNotSent = (error) =>
  NO_KEY.has(error?.code) && !error.leftBefore;

/** The first send had left already; only the second one got no key. */
export function leftBefore(error) {
  if (KEY_FAILED.has(error?.code)) error.leftBefore = true;
  return error;
}

/** Such a second key may come as soon as the connection is back. */
export const waitsForKey = (error) =>
  Boolean(error?.leftBefore) && NO_KEY.has(error.code);

const isOffline = () => !onlineManager.isOnline();

export const NO_CONNECTION =
  "Your browser has no connection, so nothing was sent. Try again when it is back.";

const NOT_REACHED =
  "Your browser couldn't reach Future AGI, so nothing was sent. Try again in a moment.";

/** The failure of an action: when it had no connection, that nothing was sent. */
export function sayNotSent(error) {
  if (wasNotSent(error) && error.status == null) {
    if (isOffline()) error.message = NO_CONNECTION;
    else if (error.code === "session_exchange_unavailable")
      error.message = NOT_REACHED;
  }
  return error;
}

/** Asked again, this action would wait and then start later by itself. */
export const wouldWait = (error) => wasNotSent(error) && isOffline();
