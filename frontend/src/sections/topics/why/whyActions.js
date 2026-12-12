import { useSyncExternalStore } from "react";

// Actions a later part of the explainer adds to a card that is already on
// the page: the card shows the action only once it is registered, and shows
// nothing in its place before. An action is a component.

/**
 * The replay of a change; it takes `{ eventId }`. The id is the same as
 * the verdict's replay action.
 */
export const REPLAY_ACTION = "replay";

const actions = new Map();
const listeners = new Set();

const notify = () => listeners.forEach((listener) => listener());

/**
 * Registers `Component` as the action `name`. Returns the function that
 * removes it again, which leaves an action registered since in place.
 */
export function registerWhyAction(name, Component) {
  // An entry of its own, so an older owner's cleanup never removes a later
  // registration, even one of the same component.
  const entry = { Component };
  actions.set(name, entry);
  notify();
  return () => {
    if (actions.get(name) !== entry) return;
    actions.delete(name);
    notify();
  };
}

function subscribe(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** The action registered as `name`, or null while there is none. */
export function useWhyAction(name) {
  return useSyncExternalStore(
    subscribe,
    () => actions.get(name)?.Component ?? null,
  );
}
