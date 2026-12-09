// The route decision of the Future AGI gateway.
//
// Generated from the Console route manifest EE serves at runtime (manifest-source.mjs, compiled by
// manifest.mjs). There is no hand-written route list here and no fallthrough: a method and path
// pair with no manifest `routes` entry is refused (default deny), and with no manifest loaded
// every pair is. Every `eeOnly` family is therefore closed, because the manifest admits none of
// them to a browser.
//
// Paths are matched raw, exactly as they will be forwarded: the `%` rule (manifest.mjs)
// runs first, so an encoding can never become a new segment, a dot segment, a disguised
// literal or a second decode upstream, and a `#` (which fetch would cut) is refused. What the
// gateway matched is what EE receives; upstream.mjs refuses to forward anything else.
import {
  EMPTY_ROUTE_MANIFEST,
  pathEncodingAllowed,
  ROLE_RANK,
  ROUTE_METHODS,
} from "./manifest.mjs";

/**
 * Decide one request. `reason` is a stable code for logs and the refusal body.
 *
 * @returns {{ allowed: true, route: object, scoped: Array<[string, string]> } | { allowed: false, reason: "path_refused" | "route_not_in_manifest" }}
 */
export function decideRoute(method, path, manifest = EMPTY_ROUTE_MANIFEST) {
  if (!pathEncodingAllowed(path))
    return { allowed: false, reason: "path_refused" };
  const found = manifest.match(method, path);
  if (found === undefined)
    return { allowed: false, reason: "route_not_in_manifest" };
  return { allowed: true, route: found.route, scoped: found.scoped };
}

/**
 * Decide a CORS preflight. The manifest admits no OPTIONS route, so a preflight is judged by its path:
 * it is admitted when some method a manifest route may name is admitted on that path, and otherwise refused
 * with the reason `decideRoute` gives every method there.
 *
 * @returns {{ allowed: true, route: object, scoped: Array<[string, string]> } | { allowed: false, reason: "path_refused" | "route_not_in_manifest" }}
 */
export function decidePreflight(path, manifest = EMPTY_ROUTE_MANIFEST) {
  for (const method of ROUTE_METHODS) {
    const decision = decideRoute(method, path, manifest);
    if (decision.allowed) return decision;
  }
  return decideRoute("OPTIONS", path, manifest);
}

/**
 * The role floor and scope parameters, checked once the caller's claims are known. A hidden
 * feature's route (manifest `hidden`) skips the role floor: it answers 404 for every role, so a
 * 403 never says that a route the Console does not have exists for a higher role.
 */
export function decideIdentity(decision, claims) {
  const floor =
    decision.route.hiddenBy === undefined ? ROLE_RANK[decision.route.role] : 0;
  if ((ROLE_RANK[claims.role] ?? 0) < floor)
    return { allowed: false, reason: "role_below_floor" };
  if (
    decision.route.hiddenBy === undefined &&
    decision.route.emergency !== undefined &&
    (claims.auth_method !== "session" ||
      (decision.route.emergency === "organization"
        ? claims.emergency_control !== "organization" ||
          !["owner", "admin"].includes(claims.role)
        : !["workspace", "organization"].includes(claims.emergency_control)))
  )
    return { allowed: false, reason: "role_below_floor" };
  const scope = { orgId: claims.org_id, workspaceId: claims.workspace_id };
  if (decision.scoped.some(([field, value]) => value !== scope[field]))
    return { allowed: false, reason: "scope_pivot" };
  return { allowed: true };
}

export function isAllowedRoute(method, path, manifest = EMPTY_ROUTE_MANIFEST) {
  return decideRoute(method, path, manifest).allowed;
}

/** True when some method is admitted on this path. */
export function isAllowedPath(path, manifest = EMPTY_ROUTE_MANIFEST) {
  return ["GET", "POST", "PUT", "PATCH", "DELETE"].some((method) =>
    isAllowedRoute(method, path, manifest),
  );
}

/** True for routes whose body class is `bundle` (bundle uploads and file writes). */
export function isBundleRoute(method, path, manifest = EMPTY_ROUTE_MANIFEST) {
  const decision = decideRoute(
    String(method || "GET").toUpperCase(),
    path,
    manifest,
  );
  return decision.allowed && decision.route.body === "bundle";
}
