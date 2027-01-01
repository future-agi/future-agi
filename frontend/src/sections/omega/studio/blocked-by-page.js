// Whether this page itself refused to show Studio. The browser reports each
// frame that the page's own rule (Content-Security-Policy, frame-src) blocks;
// Studio is not even asked then, so restarting it cannot help. The rule names
// http://127.0.0.1 and http://localhost. It has no way to name an address such
// as http://[::1], which omega dev can be told to use.
import { useCallback, useLayoutEffect, useRef } from "react";

export const BLOCKED_BY_PAGE = "blocked-by-page";

const originOf = (address) => {
  try {
    return new URL(address).origin;
  } catch {
    return null;
  }
};

/**
 * EmbeddedSurface's `explainNoHello` for Studio: BLOCKED_BY_PAGE, or undefined
 * for the shared diagnosis.
 */
export function useBlockedByPage(origin) {
  const blocked = useRef(false);
  // Before the browser can report anything: the report comes in a task of its
  // own, after the frame was put into the page.
  useLayoutEffect(() => {
    blocked.current = false;
    const onViolation = (event) => {
      if (event.disposition !== "enforce") return;
      if (event.effectiveDirective !== "frame-src") return;
      if (originOf(event.blockedURI) === origin) blocked.current = true;
    };
    document.addEventListener("securitypolicyviolation", onViolation);
    return () =>
      document.removeEventListener("securitypolicyviolation", onViolation);
  }, [origin]);
  return useCallback(
    () => (blocked.current ? BLOCKED_BY_PAGE : undefined),
    [],
  );
}
