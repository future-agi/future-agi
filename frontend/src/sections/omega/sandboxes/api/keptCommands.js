import { OMEGA_STATE } from "../../shared/omegaStates";
import { wasNotSent } from "../lib/notSent";
import { isRouteRefusedByGateway } from "../lib/routeCapabilities";

/**
 * A command that goes on without this page. It is started with one short
 * request, and its output is read from what the sandbox keeps of it: any page
 * can read that from the start, or go on after the last byte it has. Closing
 * the reader never stops the command.
 */

/**
 * The server can't keep the command: it has no room for its output now, or it
 * does not do it for this page after all. Nothing was started.
 */
const isNotKept = (error) =>
  error?.status === 507 ||
  isRouteRefusedByGateway(error) ||
  (error?.status === 400 && error.detail?.field === "detached");

const MAY_HAVE_STARTED =
  "No answer came, so it is not known whether the command started. If it did, it is in the list of commands here.";

const messageOf = (error) =>
  (error.status == null || error.status === 504) && !wasNotSent(error)
    ? MAY_HAVE_STARTED
    : error.message;

/** Waits between the tries to come back, the last one again and again. */
const TRY_AGAIN_MS = [1000, 2000, 4000, 8000, 15_000];
const TOO_MANY = 429;

/** How long to wait after a try that failed, or null when no other one helps. */
function tryAgainIn(result, tries) {
  if (result?.status === TOO_MANY) return (result.retryAfter || 5) * 1000;
  if (result?.state !== OMEGA_STATE.UNAVAILABLE) return null;
  return TRY_AGAIN_MS[Math.min(tries, TRY_AGAIN_MS.length - 1)];
}

/**
 * Reads a command, over as many connections as that takes -> { close, again,
 * done }. `onState(failure)` tells each time that one was lost or refused. A
 * person can read only so many outputs at once: that refusal is waited out. Any
 * other one ends the reading (`isUnread`) and says nothing of the command.
 * `again()` gives up a connection that may be dead and goes on after the last
 * byte on a new one, and so does the browser's word that it is online.
 */
export function readCommand(openStream, path, { onEvent, ...options } = {}) {
  let lastEventId = null;
  let stream = null;
  let tries = 0;
  let timer = null;
  let isOver = false;
  let settle;
  const done = new Promise((resolve) => {
    settle = resolve;
  });
  const end = (result) => {
    isOver = true;
    clearTimeout(timer);
    window.removeEventListener("online", open);
    settle(result);
  };
  function open() {
    if (isOver) return;
    clearTimeout(timer);
    const before = stream;
    const own = {};
    stream = own;
    before?.handle.close();
    own.handle = openStream(path, {
      ...options,
      resumable: true,
      terminalEvents: ["exit"],
      maxReconnects: 0,
      lastEventId,
      onEvent: (event) => {
        if (stream !== own) return;
        tries = 0;
        lastEventId = event.id ?? lastEventId;
        onEvent?.(event);
      },
    });
    own.handle.done.then((result) => {
      if (stream !== own || isOver) return;
      const wait = result?.ok === false ? tryAgainIn(result, tries) : null;
      if (wait === null) {
        end(result?.ok === false ? { ...result, isUnread: true } : result);
        return;
      }
      timer = setTimeout(open, wait);
      tries += 1;
    });
  }
  window.addEventListener("online", open);
  open();
  return {
    close: () => {
      end({ closed: true });
      stream.handle.close();
    },
    again: open,
    done,
  };
}

/**
 * Runs a command that goes on without this page -> { close, again, done }, with
 * the events of a streamed one; `started` says `isKept`. Where the server can't
 * keep it, it is streamed as before, and stops with the page.
 */
export function runKept({ start, read, stream }, options) {
  const { onEvent, ...others } = options;
  let isClosed = false;
  let handle = null;
  const go = (next) => {
    handle = next;
    if (isClosed) handle.close();
    return handle.done;
  };
  const run = async () => {
    let execId;
    try {
      execId = (await start()).execId;
    } catch (error) {
      if (!isNotKept(error))
        return { ...error, ok: false, message: messageOf(error) };
      return isClosed ? { closed: true } : go(stream(options));
    }
    onEvent?.({ event: "started", json: { execId, isKept: true } });
    return isClosed
      ? { closed: true }
      : go(read(execId, { ...others, onEvent }));
  };
  return {
    close: () => {
      isClosed = true;
      handle?.close();
    },
    again: () => handle?.again?.(),
    done: run(),
  };
}
