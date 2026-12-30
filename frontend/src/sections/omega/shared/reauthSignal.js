/**
 * Whether the session exchange wants a recent check that it's this person.
 *
 * Every Omega request mints its own key (sessionAssertion.js) and reports the
 * answer here, so one owner on the page (reauth/OmegaReauth.jsx) hears of it
 * whichever request it was. Exchanges overlap, so each one takes a number when
 * it starts: a slow old refusal does not undo a newer success, nor the reverse.
 */
const CLEAR = Object.freeze({ needed: false, refusedWrites: 0 });

let snapshot = CLEAR;
let count = 0;
let lastAccepted = 0;
let lastRefused = 0;
const listeners = new Set();

const set = (next) => {
  if (next === snapshot) return;
  snapshot = next;
  listeners.forEach((listener) => listener());
};

/** The number of an exchange that starts now. */
export function begin() {
  count += 1;
  return count;
}

/** `changes`: the request would change something, so a person pressed for it. */
export function refused(number, { changes = false } = {}) {
  if (listeners.size === 0 || number < lastAccepted) return;
  lastRefused = Math.max(lastRefused, number);
  if (snapshot.needed && !changes) return;
  set({
    needed: true,
    refusedWrites: snapshot.refusedWrites + (changes ? 1 : 0),
  });
}

export function accepted(number) {
  if (number < lastRefused) return;
  lastAccepted = Math.max(lastAccepted, number);
  set(CLEAR);
}

/** The person confirmed: whatever was asked before now says nothing any more. */
export const confirm = () => accepted(begin());

export const current = () => snapshot;

/**
 * With nobody left to tell, it starts over: a refusal still on its way belongs
 * to the page that was left, maybe to the person who signed out there.
 */
export function subscribe(listener) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
    if (listeners.size > 0) return;
    snapshot = CLEAR;
    lastAccepted = begin();
  };
}
