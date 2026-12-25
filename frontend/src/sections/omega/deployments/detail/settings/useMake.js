import { isUncertain, newIdempotencyKey } from "../../api/idempotency";
import { isNotSent } from "../../lib/switchover";

import { errorText, isFeatureUnavailable } from "./SettingsPrimitives";

/** How far EE's clock may be behind this browser's. */
const CLOCK_MS = 5 * 60_000;

/**
 * What was asked for and has no clear answer, by deployment, kind and input. It
 * outlives the card: a person can look at another part of the settings and
 * come back. A page that is loaded again knows nothing of it.
 */
const OPEN = new Map();
export const forgetOpenWishesForTests = () => OPEN.clear();

/** The same wish, whatever the order in which its events were ticked. */
const wishOf = (input) =>
  JSON.stringify(input, (_, value) =>
    Array.isArray(value) ? [...value].sort() : value,
  );

/**
 * The row that came after somebody asked for it here. `known` are the rows from
 * before. Without them only the time of a row tells, where EE gives it.
 * `isOlder`: it came since, and EE says that it was made earlier. That is a
 * colleague's, or EE's clock is behind this browser's.
 */
function newRow({ known, since, like }, rows) {
  const isOld = (row) => Date.parse(row.createdAt) < since - CLOCK_MS;
  const came = rows.filter(
    (row) =>
      like(row) &&
      (known ? !known.has(row.id) : Number.isFinite(Date.parse(row.createdAt))),
  );
  const row = came.find((one) => !isOld(one)) ?? null;
  return { row, isOlder: Boolean(known && !row && came.length > 0) };
}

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
 * `send(input, key)` sends it, `rows` is the list as it was (nothing when it is not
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
export function useMake(of, kind, fallback, { keepsKeys = true } = {}) {
  const card = `${of}/${kind}`;
  if (!OPEN.has(card)) OPEN.set(card, new Map());
  const open = OPEN.get(card);

  const note = (rows) => {
    for (const [asked, entry] of open) {
      const { row, isOlder } = newRow(entry, rows);
      if (!row && entry.seen) open.delete(asked);
      Object.assign(entry, { seen: row, isOlder });
    }
  };

  const make = async ({ input, send, rows, read, like }) => {
    const asked = wishOf(input);
    const settle = () => open.delete(asked);
    let earlier = open.get(asked);
    if (earlier && (earlier.seen || !keepsKeys)) {
      const now = await read();
      if (!now && !earlier.seen)
        return {
          error:
            "The last one may be made all the same, and the list could not be read to look for it. So nothing was sent. Try again.",
        };
      // Reading it has noted what stands there now.
      earlier = open.get(asked);
      if (earlier?.seen) {
        settle();
        return { row: earlier.seen };
      }
    }
    const entry = earlier ?? {
      input,
      key: newIdempotencyKey(kind),
      known: rows ? new Set(rows.map((row) => row.id)) : null,
      since: Date.now(),
      seen: null,
      like,
    };
    open.set(asked, entry);
    try {
      // The input as it went out first: the key belongs to it.
      const answer = await send(entry.input, entry.key);
      settle();
      return { answer };
    } catch (error) {
      const reason = errorText(error, fallback);
      if (
        isNotSent(error) ||
        !isUncertain(error) ||
        isFeatureUnavailable(error)
      ) {
        if (!earlier) settle();
        return { error: reason };
      }
      const now = await read();
      if (entry.seen) {
        settle();
        return { row: entry.seen };
      }
      if (entry.isOlder)
        return {
          error: `${reason} The list has one like it now, from an earlier time by the server's clock: look whether it is yours before you try again.`,
        };
      const again = keepsKeys
        ? "Trying again on this page does not make a second one."
        : "Trying again on this page looks there first.";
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
