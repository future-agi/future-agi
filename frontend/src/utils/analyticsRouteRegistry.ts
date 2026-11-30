import type { RouteObject } from "react-router-dom";

// The route tree the router last committed, for analytics that report pages
// by their route template (see analyticsRoutePath). Unset until the router
// has rendered its final tree.
let registeredRoutes: RouteObject[] | undefined;

// The tree used until the router has committed one: the app starts analytics
// before the router knows the deployment mode, so this holds every route the
// app registers in any mode.
let startupRoutes: RouteObject[] | undefined;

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

/**
 * Sets the tree used while no committed tree is registered. Returns a cleanup
 * that unsets it, unless another startup tree has been set since.
 */
export function setStartupAnalyticsRoutes(
  routes: RouteObject[] | null | undefined,
): () => void {
  const next = routes?.length ? routes : undefined;
  startupRoutes = next;
  return () => {
    if (startupRoutes === next) startupRoutes = undefined;
  };
}

/** The committed tree, or the startup tree before the router has committed. */
export function getAnalyticsRoutes(): RouteObject[] | undefined {
  return registeredRoutes ?? startupRoutes;
}
