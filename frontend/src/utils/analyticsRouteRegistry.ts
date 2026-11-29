import type { RouteObject } from "react-router-dom";

// The route tree the router last committed, for analytics that report pages
// by their route template (see analyticsRoutePath). Unset until the router
// has rendered its final tree.
let registeredRoutes: RouteObject[] | undefined;

/**
 * Registers the committed route tree. Returns a cleanup that unregisters it,
 * unless a newer tree has been registered since.
 */
export function setAnalyticsRoutes(
  routes: RouteObject[] | null | undefined,
): () => void {
  const next = routes?.length ? routes : undefined;
  registeredRoutes = next;
  return () => {
    if (registeredRoutes === next) registeredRoutes = undefined;
  };
}

export function getAnalyticsRoutes(): RouteObject[] | undefined {
  return registeredRoutes;
}
