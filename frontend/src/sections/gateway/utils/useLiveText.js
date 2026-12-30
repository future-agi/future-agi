import { useSyncExternalStore } from "react";

// One timer for every countdown on the page, running only while one is shown.
const listeners = new Set();
let timer = null;

function subscribe(listener) {
  listeners.add(listener);
  if (timer === null) {
    timer = setInterval(() => listeners.forEach((notify) => notify()), 1000);
  }
  return () => {
    listeners.delete(listener);
    if (listeners.size === 0) {
      clearInterval(timer);
      timer = null;
    }
  };
}

const subscribeNever = () => () => {};

/**
 * What `read` returns (a string or null), read again each second while `live`.
 * The component renders again only when the text changes.
 */
export function useLiveText(read, live = true) {
  return useSyncExternalStore(live ? subscribe : subscribeNever, read);
}
