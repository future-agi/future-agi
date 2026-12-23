// Is a Console that has not said hello yet still loading, or is nothing there?
//
// The frame says hello only after its code has arrived, and on a slow line
// that takes longer than the shared surface waits for a hello
// (HELLO_TIMEOUT_MS). So before the page calls the installation broken, it
// asks the Console's own address: every Console build is served with a
// build.json that names it. Only an address that answers with something else,
// or refuses, is broken; the rest is a wait, and the page says so
// (console-copy.js, `slow`).
import { DIAGNOSIS, STILL_LOADING } from "src/sections/omega/embed";

import { consoleOrigin, isLoopbackOrigin } from "./console-config";

// How long the page keeps waiting for a Console that is there, counted from
// the frame's start and again from its load. The whole Console without
// compression on a 400 kbit/s line needs a little under two minutes.
export const CONSOLE_LOAD_LIMIT_MS = 120000;
// The same for a Console on its own origin once the frame has loaded a page:
// the browser hides what that page is, so an address that is not routed to the
// Console looks like one that is still loading.
export const CONSOLE_UNSEEN_LIMIT_MS = 30000;
const ASK_TIMEOUT_MS = 5000;

const ANSWER = Object.freeze({
  console: "console", // a Console build is served there
  other: "other", // refused, an error, or some other page
  silent: "silent", // no answer in time: a slow line, or a service that hangs
  unseen: "unseen", // another origin answered; the browser hides what
});

// build.json beside the Console's document, whatever file name that has.
export function consoleBuildUrl(src, origin = window.location.origin) {
  const url = new URL(src, origin);
  const folder = url.pathname.replace(/\/[^/]*\.[^/]*$/, "/");
  return `${url.origin}${folder.endsWith("/") ? folder : `${folder}/`}build.json`;
}

async function ask(src, { origin, fetchImpl }) {
  const sameOrigin = consoleOrigin(src, origin) === origin;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), ASK_TIMEOUT_MS);
  try {
    const response = await fetchImpl(consoleBuildUrl(src, origin), {
      mode: sameOrigin ? "same-origin" : "no-cors",
      credentials: "omit",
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

/**
 * EmbeddedSurface's `explainNoHello` for the Console.
 * @param {{ src: string, loaded: boolean, waitedMs: number }} wait  `loaded`:
 *   the frame's load event has fired (it does for an error page too)
 * @returns {Promise<string | undefined>} STILL_LOADING, a DIAGNOSIS cause, or
 *   undefined for the shared diagnosis
 */
export async function explainConsoleNoHello(
  { src, loaded, waitedMs },
  { origin = window.location.origin, fetchImpl = fetch } = {},
) {
  // A Console on this computer (a dev server): the browser's own permission
  // for local pages comes first, and the shared diagnosis knows it.
  if (isLoopbackOrigin(consoleOrigin(src, origin), origin)) return undefined;
  // An address that is broken gives the frame its error page at once. A frame
  // still without a page is waiting for the line.
  if (!loaded && waitedMs < CONSOLE_LOAD_LIMIT_MS) return STILL_LOADING;
  const answer = await ask(src, { origin, fetchImpl });
  if (answer === ANSWER.other) return undefined;
  const limit =
    answer === ANSWER.unseen ? CONSOLE_UNSEEN_LIMIT_MS : CONSOLE_LOAD_LIMIT_MS;
  if (waitedMs < limit) return STILL_LOADING;
  return answer === ANSWER.console ? DIAGNOSIS.tooSlow : undefined;
}
