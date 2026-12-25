import { useRef } from "react";

import { isUncertain, newIdempotencyKey } from "../../api/idempotency";

import { errorText } from "./SettingsPrimitives";

/** The row of `now` that `before` does not have; null when it cannot be told. */
const newRow = (before, now, like) => {
  const known = new Set(before.map((row) => row.id));
  return now.find((row) => !known.has(row.id) && like(row)) ?? null;
};

/**
 * Ask EE to make one thing, and say what became of it. An answer can get lost
 * after the work is done, so the list is read again then. Resolves to
 *  - `{ answer }`: what EE answered;
 *  - `{ row }`: no answer came, but the list now has what was asked for;
 *  - `{ error }`: what to say. EE refused, or nobody knows.
 *
 * `send(key)` sends it, `rows` is the list as it was (null when it is not
 * known), `read` reads it again (null when it cannot), `like` tells the thing
 * from one that somebody else made meanwhile. The same thing asked for again
 * after a lost answer carries the same key: where EE keeps keys, it makes no
 * second one.
 */
export function useMake(kind, fallback) {
  const lost = useRef(null);
  return async ({ input, send, rows, read, like }) => {
    const asked = JSON.stringify(input);
    const key =
      lost.current?.asked === asked
        ? lost.current.key
        : newIdempotencyKey(kind);
    lost.current = null;
    try {
      return { answer: await send(key) };
    } catch (error) {
      const reason = errorText(error, fallback);
      if (!isUncertain(error)) return { error: reason };
      lost.current = { asked, key };
      const now = await read();
      if (!rows || !now)
        return {
          error: `${reason} It may be made all the same: reload the page and look before you try again.`,
        };
      const row = newRow(rows, now, like);
      if (!row) return { error: `${reason} It is not in the list so far.` };
      lost.current = null;
      return { row };
    }
  };
}
