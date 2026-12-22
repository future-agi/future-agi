import { useEffect, useState } from "react";

// The shell's always-mounted hosts that open on demand (the ⌘K palette, the
// ? sheet, the run tray and the page commands) load beside the page, except
// when the app opens straight on a change explanation (a shared link, a
// reload): then they load once the page has had its turn, when the browser
// is next idle after a short wait, or at once on the first key or pointer
// press. Loaded beside that page, parsing and running their chunks held its
// headline back by about a second on a busy machine (4 s instead of under
// 3). Every other page keeps them as it had them.

// How long after the shell mounts the hosts wait before asking for idle time.
export const HOSTS_WAIT_MS = 2500;
// The longest the idle request waits before the hosts load anyway.
export const HOSTS_IDLE_TIMEOUT_MS = 2000;

const PRESSES = ["keydown", "pointerdown"];

// /dashboard/insights/:project/reports/why/:explanation, as the hub's
// prefetch reads it (whyPrefetch.js), kept here so the shell stays light.
const WHY_LINK = /^\/dashboard\/insights\/[^/]+\/reports\/why\/[^/]+\/?$/;

/** Whether the shell opening on `pathname` holds its hosts back. */
export function defersHosts(pathname) {
  return WHY_LINK.test(String(pathname ?? ""));
}

/**
 * True once the on-demand hosts may load: at once unless `defer` was true
 * when the shell mounted (a later page change does not hold them back).
 */
export function useHostsReady(defer = false) {
  const [ready, setReady] = useState(() => !defer);
  useEffect(() => {
    if (ready) return undefined;
    let idle = null;
    const go = () => setReady(true);
    const timer = window.setTimeout(() => {
      if (typeof window.requestIdleCallback === "function") {
        idle = window.requestIdleCallback(go, {
          timeout: HOSTS_IDLE_TIMEOUT_MS,
        });
      } else {
        go();
      }
    }, HOSTS_WAIT_MS);
    PRESSES.forEach((name) =>
      window.addEventListener(name, go, { capture: true }),
    );
    return () => {
      window.clearTimeout(timer);
      if (idle != null && typeof window.cancelIdleCallback === "function") {
        window.cancelIdleCallback(idle);
      }
      PRESSES.forEach((name) =>
        window.removeEventListener(name, go, { capture: true }),
      );
    };
  }, [ready]);
  return ready;
}
