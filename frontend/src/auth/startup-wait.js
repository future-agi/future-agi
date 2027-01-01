// The start-up read of the signed-in user, refused with 429 or a transient
// 5xx / network failure: the session is fine, so AuthProvider keeps it, the
// page says why it waits (guard/too-many-requests.jsx or
// guard/service-unavailable.jsx), and the read is asked again once the wait
// ends (or immediately on manual retry for 5xx/network outages).

const SECOND = 1000;
// With no Retry-After, or one the browser may not read: the limit is counted by
// the minute.
const FALLBACK_SECONDS = 60;
// Never at once, and never so long that the page seems dead.
const MIN_SECONDS = 5;
const MAX_SECONDS = 300;
// Bounded exponential backoff for 5xx / network start-up failures: fast enough
// to recover right after a brief database restart, capped to stay gentle.
const UNAVAILABLE_BASE_SECONDS = 2;
const UNAVAILABLE_MAX_SECONDS = 30;
// Up to this much of the wait is added at random, so the tabs that were refused
// together do not come back together.
const SPREAD = 0.2;

export const isTooManyRequests = (error) => error?.statusCode === 429;

export function isStartupUnavailable(error) {
  if (!error || error.code === "user_not_found") return false;
  const status = error.statusCode ?? error.response?.status;
  if (status === 429) return false;
  if (typeof status === "number") {
    return status === 408 || status >= 500;
  }
  if (error.code === "ERR_CANCELED" || error.transportCode === "ERR_CANCELED") {
    return false;
  }
  return (
    Boolean(error.transportCode) ||
    error.code === "ERR_NETWORK" ||
    error.code === "ECONNABORTED" ||
    error.code === "ETIMEDOUT" ||
    error.isAxiosError === true ||
    (error.response == null && error.request != null)
  );
}

/** How long to wait, in ms, for the Retry-After seconds of a 429 (undefined: unknown). */
export function startupWaitMs(retryAfterSeconds) {
  const seconds = Number.isFinite(retryAfterSeconds)
    ? Math.min(Math.max(retryAfterSeconds, MIN_SECONDS), MAX_SECONDS)
    : FALLBACK_SECONDS;
  return Math.round(seconds * (1 + SPREAD * Math.random()) * SECOND);
}

/** Bounded exponential backoff wait, in ms, for a 5xx or network start-up failure. */
export function startupUnavailableWaitMs(attempt = 1) {
  const step = Math.max(1, Number.isFinite(attempt) ? Math.floor(attempt) : 1);
  const seconds = Math.min(
    UNAVAILABLE_BASE_SECONDS * 2 ** (step - 1),
    UNAVAILABLE_MAX_SECONDS,
  );
  return Math.round(seconds * (1 + SPREAD * Math.random()) * SECOND);
}

// "About a minute" holds for the longest wait of a limit counted by the minute.
const ABOUT_A_MINUTE_MS = 75 * SECOND;

export const TOO_MANY_REQUESTS_TITLE = "Too many requests";

/** What a page says below that title while the read waits. */
export const tooManyRequestsText = (waitMs) =>
  `Your account sent more requests than the server takes in a short time. You are still signed in. This page loads by itself ${
    waitMs <= ABOUT_A_MINUTE_MS ? "in about a minute" : "in a few minutes"
  }.`;

export const SERVICE_UNAVAILABLE_TITLE = "Server temporarily unavailable";

/** What a page says below that title while the read retries after an outage. */
export const serviceUnavailableText = (waitMs, retrying = false) => {
  if (retrying) {
    return "Checking if the server is available. You are still signed in.";
  }
  const seconds = Math.max(1, Math.round(waitMs / SECOND));
  return `The server is not available right now. You are still signed in. Trying again automatically in about ${seconds} ${
    seconds === 1 ? "second" : "seconds"
  }.`;
};

/**
 * Call `ask` once after `waitMs`. A tab nobody looks at asks when it is looked
 * at again, so that many open tabs do not spend the next minute's requests.
 * Returns the function that calls it off.
 */
export function askAgainLater(waitMs, ask) {
  let timer = null;
  const whenSeen = () => {
    if (document.visibilityState === "hidden") return;
    stop();
    ask();
  };
  function stop() {
    clearTimeout(timer);
    document.removeEventListener("visibilitychange", whenSeen);
  }
  timer = setTimeout(() => {
    document.addEventListener("visibilitychange", whenSeen);
    whenSeen();
  }, waitMs);
  return stop;
}
