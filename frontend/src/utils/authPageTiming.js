import { Events, trackEvent } from "src/utils/Mixpanel";

// One-time "auth_page_timing" event for the login and register pages, so the
// first-paint work on them can be measured on real visitors. It never throws
// and never blocks rendering: every read is guarded, the observer is passive,
// and the event is sent from a timer or a user/visibility event.

const AUTH_ROUTES = {
  "/auth/jwt/login": "login",
  "/auth/jwt/register": "register",
};
// The event is sent this long after the last LCP candidate (or after the page
// mounted, when the browser reports none).
const LCP_SETTLE_MS = 2500;

const landingRoute = () => {
  try {
    return AUTH_ROUTES[window.location.pathname.replace(/\/+$/, "")] || null;
  } catch {
    return null;
  }
};

// Only a document that was opened on one of these pages counts as an auth page
// load: signing in from the dashboard later is not a first paint.
const landedOn = landingRoute();

const milestones = {};
let started = false;
let sent = false;

const now = () => {
  try {
    return Math.round(performance.now());
  } catch {
    return null;
  }
};

// Record when a boot step finished (first call wins), e.g. "auth_chunk_loaded_ms".
export function markAuthTiming(name) {
  try {
    if (landedOn && milestones[name] === undefined) milestones[name] = now();
  } catch {
    // Measurement must never affect the page.
  }
}

const round = (value) =>
  typeof value === "number" && Number.isFinite(value)
    ? Math.round(value)
    : null;

const formFactor = () => {
  try {
    return window.matchMedia("(max-width: 899.95px)").matches
      ? "mobile"
      : "desktop";
  } catch {
    return "unknown";
  }
};

const firstPaint = (name) => {
  try {
    return round(
      performance.getEntriesByName(name).find(Boolean)?.startTime ?? null,
    );
  } catch {
    return null;
  }
};

const ttfb = () => {
  try {
    return round(performance.getEntriesByType("navigation")[0]?.responseStart);
  } catch {
    return null;
  }
};

export function buildAuthPageTiming(route, lcp) {
  return {
    route,
    form_factor: formFactor(),
    ttfb_ms: ttfb(),
    fcp_ms: firstPaint("first-contentful-paint"),
    lcp_ms: round(lcp),
    auth_chunk_loaded_ms: round(milestones.auth_chunk_loaded_ms),
    deployment_info_ms: round(milestones.deployment_info_ms),
  };
}

/**
 * Start measuring this page load. Safe to call from every render of the login
 * and register views: only the first call on a document that landed on an auth
 * page does anything, and the event is sent once.
 */
export function reportAuthPageTiming(route) {
  try {
    if (started || !landedOn || route !== landedOn) return;
    started = true;

    let lcp = null;
    let observer = null;
    let timer = null;
    const cleanups = [];

    const send = () => {
      if (sent) return;
      sent = true;
      try {
        clearTimeout(timer);
        observer?.disconnect();
        cleanups.forEach((undo) => undo());
        trackEvent(Events.authPageTiming, buildAuthPageTiming(route, lcp));
      } catch {
        // Never surface a measurement failure.
      }
    };
    const settleLater = () => {
      clearTimeout(timer);
      timer = setTimeout(send, LCP_SETTLE_MS);
    };

    if (typeof PerformanceObserver === "function") {
      try {
        observer = new PerformanceObserver((list) => {
          const entries = list.getEntries();
          const last = entries[entries.length - 1];
          if (last) lcp = last.startTime;
          settleLater();
        });
        observer.observe({ type: "largest-contentful-paint", buffered: true });
      } catch {
        observer = null;
      }
    }
    settleLater();

    // The browser stops reporting LCP at the first input, and a hidden tab may
    // never run the timer again: send what is known.
    ["keydown", "pointerdown"].forEach((type) => {
      window.addEventListener(type, send, { once: true, capture: true });
      cleanups.push(() => window.removeEventListener(type, send, true));
    });
    const onVisibility = () => {
      if (document.visibilityState === "hidden") send();
    };
    document.addEventListener("visibilitychange", onVisibility);
    cleanups.push(() =>
      document.removeEventListener("visibilitychange", onVisibility),
    );
  } catch {
    // Never surface a measurement failure.
  }
}
