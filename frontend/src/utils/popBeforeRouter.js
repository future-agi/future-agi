// Chrome calls the popstate listeners of the window in the order they were added; the
// capture option changes nothing there. BrowserRouter adds its own when the app starts,
// so a guard that a page adds later is asked when Back has already left that page. This
// listener is added when main.jsx loads, before the router's, and asks the guards.
const guards = new Set();

window.addEventListener(
  "popstate",
  (event) => {
    for (const guard of [...guards]) {
      guard(event);
      // Set by stopImmediatePropagation: this step is the guard's now.
      if (event.cancelBubble) return;
    }
  },
  true,
);

/**
 * Ask `guard` about every step of Back and Forward before the router sees it. It keeps
 * the step from the router with `event.stopImmediatePropagation()`. Returns the function
 * that takes the guard away.
 */
export function onPopBeforeRouter(guard) {
  guards.add(guard);
  return () => guards.delete(guard);
}
