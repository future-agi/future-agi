// The verbs only a person in an interactive Future AGI session may use, so an API key never
// acts as a person: deciding an approval, sharing, settings, an agent's learning controls, a
// workspace credential's writes and the like. Which routes those are is the route policy's
// `sessionOnly` list (route-policy.mjs), deployment configuration kept with the policy file and
// held to every operation EE's customer contract marks `x-omega-human-only` that the manifest
// routes. An assertion that names any other authentication method (`api_key`, a personal API key
// from an SDK or CI) gets 403 here and never reaches EE, so an agent holding a key cannot approve
// its own egress request or rewrite its sandbox settings.
//
// Reading stays open to a key unless the policy or manifest marks the route human-only.
// The decision is on the verified claims, not on which credential the caller presented, so
// a pre-minted assertion that says `api_key` is refused on the Console origin too. EE also
// enforces human-only routes itself; this module provides the gateway edge defence-in-depth layer.

/** The one method that proves a person is present. */
const HUMAN_SESSION = "session";

/** Throws when an entry names no route the manifest admits. */
export function checkSessionOnlyRoutes(manifest, routes) {
  for (const id of routes) {
    if (
      !manifest.routes.some((entry) => `${entry.method} ${entry.path}` === id)
    ) {
      throw new Error(`Session-only route ${id} names no manifest route.`);
    }
  }
}

/**
 * null when the caller may use the matched route; else the refusal (fails closed on any other
 * method). Enforces both the manifest's `humanOnly: true` flag and the route policy's
 * `sessionOnly` set of "METHOD /template" ids.
 */
export function decideSessionOnly(route, claims, routes = new Set()) {
  const isHumanOnly =
    route?.humanOnly === true || routes.has(`${route.method} ${route.path}`);
  if (!isHumanOnly) return null;
  if (claims?.auth_method === HUMAN_SESSION) return null;
  return {
    status: 403,
    error: "omega_human_session_required",
    reason: "session_only_verb",
  };
}
