// What this page load remembers of the hub's first-visit strip, per user:
// the history entry it appeared on (its key and pathname) and whether it
// has retired. It outlives a remount of the frame, and stands in for
// storage when storage is blocked. HubFirstVisitStrip reads and writes it.
export const pageLoad = new Map();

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
