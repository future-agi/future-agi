import { matchRoutes, type RouteObject } from "react-router-dom";

// Use the same branch ranking as useRoutes. Render only route definitions:
// match.pathname, match.pathnameBase and param *values* contain local IDs.
// Returns null when no route matches.
export function analyticsRouteTemplate(
  routes: RouteObject[] | null | undefined,
  pathname: string,
): string | null {
  const matches = matchRoutes(routes ?? [], { pathname });
  if (!matches) return null;

  let segments: string[] = [];
  for (const { route, params } of matches) {
    if (!route.path) continue; // Index routes and pathless layouts add no path.
    if (route.path.startsWith("/")) segments = []; // Absolute child template.
    for (const part of route.path.split("/")) {
      if (!part) continue;
      if (part.startsWith(":") && part.endsWith("?")) {
        if (params[part.slice(1, -1)] == null) continue;
      }
      // Parameters, splats (including a 404 catch-all), and unfamiliar route
      // syntax get a single placeholder independent of the input's contents.
      segments.push(/^[\w-]+$/.test(part) ? part : ":id");
    }
  }
  return `/${segments.join("/")}`;
}

export function analyticsRoutePath(
  routes: RouteObject[] | null | undefined,
  pathname: string,
): string {
  return analyticsRouteTemplate(routes, pathname) ?? "/:id";
}
