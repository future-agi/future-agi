// What this page load remembers of the hub's first-visit strip, per user:
// the history entry it appeared on (its key and pathname) and whether it
// has retired. It outlives a remount of the frame, and stands in for
// storage when storage is blocked. HubFirstVisitStrip reads and writes it.
export const pageLoad = new Map();

// The strip's × button tip. "the title", not its name: a tab has it too.
export const HUB_STRIP_HIDE_TIP = "Hide. The ⓘ by the title brings it back.";

/** Forgets this page load's state, as a reload does. For tests. */
export function resetHubFirstVisitStrip() {
  pageLoad.clear();
}

/**
 * Retires the strip on the viewer's own action that keeps the page's
 * pathname (starting a run replaces ?new=1 with ?run=…): any navigation
 * retires it, and that is one, unlike a page settling its own URL. Call it
 * before navigating.
 */
export function retireHubFirstVisitStrip() {
  pageLoad.forEach((entry) => {
    entry.gone = true;
  });
}
