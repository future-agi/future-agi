import { useEffect } from "react";
import { useLocation } from "react-router-dom";

import { notifyRouteCommitted } from "./posthog";

/**
 * Tells PostHog that a page has rendered. Place it next to <Outlet /> inside
 * the same <Suspense> boundary: its effect runs only once the new page has
 * committed, never while a lazily loaded page is still loading and the
 * previous page is hidden in the DOM. Renders nothing.
 */
export default function ReplayResumeOnCommit() {
  const { pathname } = useLocation();
  useEffect(() => {
    notifyRouteCommitted();
  }, [pathname]);
  return null;
}
