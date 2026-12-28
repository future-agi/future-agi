// Is a Console that has not said hello yet still loading, or is nothing there?
//
// The frame says hello only after its code has arrived, and on a slow line
// that takes longer than the shared surface waits for a hello
// (HELLO_TIMEOUT_MS). So before the page calls the installation broken, it
// looks at what the frame holds, which it can for a Console on this site, and
// asks the Console's own address: every Console build is served with a
// build.json that names it. Only an address that answers with something else,
// or refuses, is broken. A Console that is there while the frame holds an error
// page (it restarted as the frame loaded) is loaded once more; the rest is a
// wait, and the page says so (console-copy.js, `slow`).
import { DIAGNOSIS, LOAD_AGAIN, STILL_LOADING } from "src/sections/omega/embed";

import { consoleOrigin, isLoopbackOrigin } from "./console-config";

// How long the page keeps waiting for a Console that is there, counted from
// the frame's start and again from its load. The whole Console without
// compression on a 400 kbit/s line needs a little under two minutes.
export const CONSOLE_LOAD_LIMIT_MS = 120000;
// The same once the frame has loaded a page that is not the Console's while the
// address stays silent, and for a Console on its own origin: the browser hides
// what that page is, so an address that is not routed to the Console looks like
// one that is still loading.
export const CONSOLE_UNSEEN_LIMIT_MS = 30000;
// A frame that still has no page after this, while the Console answers a
// question asked later, lost its page on the way: Safari shows nothing for a cut
// connection. A page that was only slow is asked for once more, never twice.
export const CONSOLE_EMPTY_LIMIT_MS = 15000;
const ASK_TIMEOUT_MS = 5000;
// One lost question says nothing about the address: a bad answer is asked for
// once more after this.
export const ASK_AGAIN_MS = 1000;

const ANSWER = Object.freeze({
  console: "console", // a Console build is served there
  other: "other", // refused, an error, or some other page
  silent: "silent", // no answer in time: a slow line, or a service that hangs
  unseen: "unseen", // another origin answered; the browser hides what
});

const HOLDS = Object.freeze({
  console: "console", // the Console's own page, whose code is on its way
  failed: "failed", // the Console's own page, which cannot load
  other: "other", // an error page, another page, or one the browser blocked
  empty: "empty", // no page yet
});

// The folder the Console is served from, whatever file name its document has.
function consoleFolder(src, origin) {
  const url = new URL(src, origin);
  const folder = url.pathname.replace(/\/[^/]*\.[^/]*$/, "/");
  return `${url.origin}${folder.endsWith("/") ? folder : `${folder}/`}`;
}

export const consoleBuildUrl = (src, origin = window.location.origin) =>
  `${consoleFolder(src, origin)}build.json`;

// What a frame on this site holds. The Console's page takes its scripts from its
// own folder; this app's page or a gateway's error page does not. Before the
// frame's load event any other page is only the empty one it starts with, except
// one that cannot be read: that is the browser's own error page, which Firefox
// shows for a cut connection without a load event.
function frameHolds(frame, folder, loaded) {
  let page = null;
  try {
    page = frame?.contentDocument ?? null;
  } catch {
    // Not readable: not a page of this site.
  }
  const scripts = [...(page?.querySelectorAll("script[src]") ?? [])]
    .map((script) => script.src)
    .filter((src) => src.startsWith(folder));
  if (scripts.length === 0)
    return loaded || (frame && !page) ? HOLDS.other : HOLDS.empty;
  return page.querySelector('#root [role="alert"]') || lost(frame, scripts)
    ? HOLDS.failed
    : HOLDS.console;
}

// Did one of the page's own scripts get an error for an answer? Then nothing in
// the page can say so, or say hello. (A browser that does not keep the status
// of an answer leaves it a wait.)
function lost(frame, scripts) {
  const answers =
    frame.contentWindow?.performance?.getEntriesByType?.("resource") ?? [];
  return answers.some(
    (answer) => answer.responseStatus >= 400 && scripts.includes(answer.name),
  );
}

async function askOnce(src, { origin, fetchImpl }) {
  const sameOrigin = consoleOrigin(src, origin) === origin;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), ASK_TIMEOUT_MS);
  try {
    const response = await fetchImpl(consoleBuildUrl(src, origin), {
      mode: sameOrigin ? "same-origin" : "no-cors",
      // Behind a sign-in proxy the Console's files need this site's cookies.
      credentials: sameOrigin ? "same-origin" : "omit",
      cache: "no-store",
      referrerPolicy: "no-referrer",
      signal: controller.signal,
    });
    if (!sameOrigin) return ANSWER.unseen;
    if (!response.ok) return ANSWER.other;
    const body = JSON.parse(await response.text());
    return typeof body?.build === "string" ? ANSWER.console : ANSWER.other;
  } catch {
    return controller.signal.aborted ? ANSWER.silent : ANSWER.other;
  } finally {
    clearTimeout(timer);
  }
}

async function ask(src, options) {
  const answer = await askOnce(src, options);
  if (answer !== ANSWER.other) return answer;
  await new Promise((resolve) => {
    setTimeout(resolve, ASK_AGAIN_MS);
  });
  return askOnce(src, options);
}

/**
 * EmbeddedSurface's `explainNoHello` for the Console.
 * @param {{ src: string, loaded: boolean, waitedMs: number,
 *   frame?: HTMLIFrameElement | null, loadedAgain?: boolean }} wait
 *   `loaded`: the frame's load event has fired (in Chromium also for a cut
 *   connection); `loadedAgain`: LOAD_AGAIN was already followed
 * @returns {Promise<string | undefined>} STILL_LOADING, LOAD_AGAIN, a DIAGNOSIS
 *   cause, or undefined for the shared diagnosis
 */
export async function explainConsoleNoHello(
  { src, loaded, waitedMs, frame, loadedAgain = false },
  { origin = window.location.origin, fetchImpl = fetch } = {},
) {
  // A Console on this computer (a dev server): the browser's own permission
  // for local pages comes first, and the shared diagnosis knows it.
  if (isLoopbackOrigin(consoleOrigin(src, origin), origin)) return undefined;
  const look = () =>
    consoleOrigin(src, origin) === origin
      ? frameHolds(frame, consoleFolder(src, origin), loaded)
      : null;
  const holds = look();
  if (holds === HOLDS.failed)
    return loadedAgain ? DIAGNOSIS.tooSlow : LOAD_AGAIN;
  if (holds === HOLDS.console)
    return waitedMs < CONSOLE_LOAD_LIMIT_MS ? STILL_LOADING : DIAGNOSIS.tooSlow;
  const answer = await ask(src, { origin, fetchImpl });
  // The question takes seconds. The Console's page may have come meanwhile, and
  // it is not thrown away for one that is asked for again.
  if (look() === HOLDS.console) return STILL_LOADING;
  if (answer === ANSWER.other) return undefined;
  // The Console is there, and this frame will never hold it as it is.
  if (holds === HOLDS.other && answer === ANSWER.console)
    return loadedAgain ? undefined : LOAD_AGAIN;
  if (
    holds === HOLDS.empty &&
    answer === ANSWER.console &&
    waitedMs >= CONSOLE_EMPTY_LIMIT_MS &&
    !loadedAgain
  )
    return LOAD_AGAIN;
  // The frame holds a page, and it is not the Console's or cannot be seen.
  const limit =
    holds === HOLDS.other || (loaded && answer === ANSWER.unseen)
      ? CONSOLE_UNSEEN_LIMIT_MS
      : CONSOLE_LOAD_LIMIT_MS;
  if (waitedMs < limit) return STILL_LOADING;
  return answer === ANSWER.console ? DIAGNOSIS.tooSlow : undefined;
}
