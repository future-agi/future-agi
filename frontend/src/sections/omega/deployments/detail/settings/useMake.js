import { useRef } from "react";

import { isUncertain, newIdempotencyKey } from "../../api/idempotency";
import { isNotSent } from "../../lib/switchover";

import { errorText } from "./SettingsPrimitives";

/** How far EE's clock may be behind this browser's. */
const CLOCK_MS = 5 * 60_000;

/**
 * The row that came after somebody asked for it here, or null. `known` are the
 * rows from before. Without them only the time of a row tells, where EE gives it.
 */
const newRow = ({ known, since, like }, rows) =>
  rows.find((row) => {
    const at = Date.parse(row.createdAt);
    const isNew = known
      ? !known.has(row.id) && !(at < since - CLOCK_MS)
      : at >= since - CLOCK_MS;
    return isNew && like(row);
  }) ?? null;

/**
 * Ask EE to make one thing, and say what became of it. An answer can get lost
 * after the work is done, so the list is read again then. Gives `[make, note]`.
 *
 * `make` resolves to
 *  - `{ answer }`: what EE answered;
 *  - `{ row }`: no answer came, but the list now has what was asked for, made
 *    since then. An equal one that a colleague made at the same time looks the
 *    same;
 *  - `{ error }`: what to say. EE refused, or nobody knows.
 *
 * `send(key)` sends it, `rows` is the list as it was (nothing when it is not
 * known), `read` reads it again and notes it (null when it cannot), `like`
 * compares a row with everything that was asked for. `keepsKeys`: EE answers a repeat with the
 * same key from its notes and makes no second one. Where it does not, the list
 * is read before a repeat, and nothing is sent when it cannot be read.
 *
 * What was asked for without a clear answer is remembered, each input with its
 * key, until an answer made it or the person was told that the list has it. A
 * refusal of the repeat says nothing about the first one. `note(rows)` is to be
 * called with every list that is read: what stood there and is deleted later
 * was made, so the next press is a new wish.
 */
export function useMake(kind, fallback, { keepsKeys = true } = {}) {
  const open = useRef(new Map());

  const note = (rows) => {
    for (const [asked, entry] of open.current) {
      const row = newRow(entry, rows);
      if (!row && entry.seen) open.current.delete(asked);
      entry.seen = row;
    }
  };

  const make = async ({ input, send, rows, read, like }) => {
    const asked = JSON.stringify(input);
    const settle = () => open.current.delete(asked);
    let earlier = open.current.get(asked);
    if (earlier && (earlier.seen || !keepsKeys)) {
      const now = await read();
      if (!now && !earlier.seen)
        return {
          error:
            "The last one may be made all the same, and the list could not be read to look for it. So nothing was sent. Try again.",
        };
      // Reading it has noted what stands there now.
      earlier = open.current.get(asked);
      if (earlier?.seen) {
        settle();
        return { row: earlier.seen };
      }
    }
    const entry = earlier ?? {
      key: newIdempotencyKey(kind),
      known: rows ? new Set(rows.map((row) => row.id)) : null,
      since: Date.now(),
      seen: null,
      like,
    };
    open.current.set(asked, entry);
    try {
      const answer = await send(entry.key);
      settle();
      return { answer };
    } catch (error) {
      const reason = errorText(error, fallback);
      if (isNotSent(error) || !isUncertain(error)) {
        if (!earlier) settle();
        return { error: reason };
      }
      const now = await read();
      if (entry.seen) {
        settle();
        return { row: entry.seen };
      }
      const again = keepsKeys
        ? "Trying again does not make a second one."
        : "Trying again looks there first.";
      return {
        error:
          now && entry.known
            ? `${reason} It is not in the list so far. ${again}`
            : `${reason} It may be made all the same. ${again}`,
      };
    }
  };
  return [make, note];
}
