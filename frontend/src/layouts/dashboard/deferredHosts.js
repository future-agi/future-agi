import { useEffect, useState } from "react";

// The shell's always-mounted hosts that open on demand (the ⌘K palette, the
// ? sheet, the run tray and the page commands) load their code once the page
// has had its turn: when the browser is next idle after a short wait, or at
// once on the first key or pointer press. Loaded beside the page, parsing
// and running their chunks held a link's own content back by about a second
// on a busy machine (a link straight to a change explanation showed its
// headline after 4 s instead of 3).

// How long after the shell mounts the hosts wait before asking for idle time.
export const HOSTS_WAIT_MS = 2500;
// The longest the idle request waits before the hosts load anyway.
export const HOSTS_IDLE_TIMEOUT_MS = 2000;

const PRESSES = ["keydown", "pointerdown"];

/** True once the on-demand hosts may load. */
export function useHostsReady() {
  const [ready, setReady] = useState(false);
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
