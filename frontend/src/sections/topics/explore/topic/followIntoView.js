// Bringing a card into view on a page whose upper sections still load: the
// map and the Explore views above "Did your evals notice?" grow after the
// first scroll and push the card back down, out of sight.

// The page settles when it has not grown for this long.
export const SETTLE_MS = 600;
// However long the page keeps growing, the card stops following it then.
export const FOLLOW_MAX_MS = 10000;
// A person who scrolls (a wheel, a touch, a key or the scrollbar) takes
// over.
const STOP_EVENTS = ["wheel", "touchmove", "keydown", "pointerdown"];
// How often the card's place on screen is checked. The page scrolls inside
// the app's own frame, whose size does not change as the sections above
// load, so a resize of the page alone does not say the card moved.
export const POLL_MS = 150;
// A move of more than this many pixels is a section above that grew.
const MOVED_PX = 2;

const topOf = (target) => {
  const box = target?.getBoundingClientRect?.();
  return Number.isFinite(box?.top) ? box.top : null;
};

/**
 * Scrolls `target` to the top of the view and keeps it there while the
 * sections above it still load, until the page has settled, the person
 * scrolls or FOLLOW_MAX_MS pass; then `onSettled` runs once. Returns the
 * clean-up, which never calls `onSettled`.
 */
export function followIntoView(target, onSettled) {
  let done = false;
  let settle = null;
  let cap = null;
  let observer = null;
  let poll = null;
  let lastTop = null;
  const scroll = (behavior) => {
    target?.scrollIntoView?.({ behavior, block: "start" });
    lastTop = topOf(target);
  };
  const stop = () => {
    done = true;
    clearTimeout(settle);
    clearTimeout(cap);
    clearInterval(poll);
    observer?.disconnect();
    for (const name of STOP_EVENTS)
      globalThis.removeEventListener?.(name, finish);
  };
  function finish() {
    if (done) return;
    stop();
    onSettled?.();
  }
  const restart = () => {
    clearTimeout(settle);
    settle = setTimeout(finish, SETTLE_MS);
  };
  scroll("smooth");
  const Observer = globalThis.ResizeObserver;
  if (Observer && globalThis.document?.body) {
    observer = new Observer(() => {
      if (done) return;
      scroll("auto");
      restart();
    });
    observer.observe(globalThis.document.body);
  }
  // The card pushed down (or up) by a section that loaded above it is
  // brought back, and the page has not settled yet.
  poll = setInterval(() => {
    if (done) return;
    const top = topOf(target);
    if (top === null || lastTop === null) {
      lastTop = top;
      return;
    }
    if (Math.abs(top - lastTop) <= MOVED_PX) return;
    scroll("auto");
    restart();
  }, POLL_MS);
  for (const name of STOP_EVENTS)
    globalThis.addEventListener?.(name, finish, { passive: true });
  cap = setTimeout(finish, FOLLOW_MAX_MS);
  restart();
  return stop;
}
