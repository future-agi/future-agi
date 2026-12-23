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

/**
 * Calls `onSilent` when a connection has gone silent. Something on the way may
 * hold the signs of life back, and then a quiet command must not be taken for a
 * lost one. So until such a sign has come, only `limit` counts, the seconds
 * after which the sandbox stops the command. Nothing counts before the first
 * word: waking a sandbox takes its time.
 */
export function silenceWatch(onSilent, limit = null) {
  let timer = null;
  let quiet = 0;
  let enough = limit
    ? Math.ceil((limit * 1000) / LOOK_MS) + QUIET_LOOKS
    : Infinity;
  const heard = () => {
    quiet = 0;
    timer ??= setInterval(() => {
      quiet += 1;
      if (quiet === enough) onSilent();
    }, LOOK_MS);
  };
  return {
    heard,
    alive() {
      enough = QUIET_LOOKS;
      heard();
    },
    end: () => clearInterval(timer),
  };
}
