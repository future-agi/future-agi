/**
 * A connection can be lost without being closed: a computer that slept, a
 * network path that is gone. Then nothing comes any more, and no error either.
 */

/** How long Stop waits for the sandbox to say that the end has come. */
export const STOP_WAIT_MS = 30_000;

/**
 * A sandbox says every 15 s that it is still there, also when nothing prints.
 * After five of these looks without a word the connection is lost. They are
 * counted, not timed: a computer that slept takes one look when it wakes.
 */
const LOOK_MS = 10_000;
const QUIET_LOOKS = 5;

/** Where another connection costs the command nothing, it is tried sooner. */
const QUIET_LOOKS_KEPT = 3;

/** Before the first word a sandbox may wake and Python may start: 2 min more. */
const START_LOOKS = 12;

/**
 * Calls `onSilent` when a connection has gone silent. Something on the way may
 * hold the signs of life back, and then a quiet command must not be taken for a
 * lost one: giving it up ends it. So until such signs come through, only `limit`
 * counts, the seconds after which the sandbox stops the command. A command that
 * goes on without its connection (`kept`) is never lost with it.
 */
export function silenceWatch(onSilent, limit = null) {
  let timer = null;
  let quiet = 0;
  let signs = 0;
  let isKept = false;
  let enough = limit
    ? Math.ceil((limit * 1000) / LOOK_MS) + QUIET_LOOKS
    : Infinity;
  const listen = (more = 0) => {
    quiet = -more;
    timer ??= setInterval(() => {
      quiet += 1;
      if (quiet === enough) onSilent();
    }, LOOK_MS);
  };
  return {
    /** The command is on its way to the sandbox. */
    asked: () => listen(START_LOOKS),
    /** An event has come. */
    heard: () => listen(),
    /** Something else has come: `isSign` when it was a sign of life, alone. */
    alive(isSign) {
      if (isSign) signs += 1;
      // One alone may be the last bit of a piece that was held back.
      if (signs === 2 && !isKept) enough = QUIET_LOOKS;
      listen();
    },
    /** The command goes on without this connection. */
    kept() {
      isKept = true;
      enough = QUIET_LOOKS_KEPT;
    },
    end: () => clearInterval(timer),
  };
}
