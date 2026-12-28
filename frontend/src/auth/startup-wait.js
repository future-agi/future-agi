// The start-up read of the signed-in user, refused with 429: one account can
// send only so many requests a minute, and somebody who opens many tabs at once
// reaches that. The session is fine, so AuthProvider keeps it, the page says why
// it waits (guard/too-many-requests.jsx), and the read is asked again after the
// server's Retry-After.

const SECOND = 1000;
// With no Retry-After, or one the browser may not read: the limit is counted by
// the minute.
const FALLBACK_SECONDS = 60;
// Never at once, and never so long that the page seems dead.
const MIN_SECONDS = 5;
const MAX_SECONDS = 300;
// Up to this much of the wait is added at random, so the tabs that were refused
// together do not come back together.
const SPREAD = 0.2;

export const isTooManyRequests = (error) => error?.statusCode === 429;

/** How long to wait, in ms, for the Retry-After seconds of a 429 (undefined: unknown). */
export function startupWaitMs(retryAfterSeconds) {
  const seconds = Number.isFinite(retryAfterSeconds)
    ? Math.min(Math.max(retryAfterSeconds, MIN_SECONDS), MAX_SECONDS)
    : FALLBACK_SECONDS;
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
