// The gateway's own route policy, read at start from the JSON file OMEGA_GATEWAY_ROUTE_POLICY_FILE
// names. It is the part of the wall that is Future AGI's decision rather than EE's manifest:
//   - `products`: which hosted product each route belongs to (an omega-route-products/v1 table,
//     product-wall.mjs);
//   - `sessionOnly`: the "METHOD /template" ids only a person in an interactive session may use
//     (session-only.mjs);
//   - `rateClasses`: ids that draw on a gateway rate class instead of their manifest class
//     (rate-class.mjs);
//   - `triggerSignature`: the ids that may take trigger signatures as their credential
//     (channel-token/manifest-credential.mjs).
// Every entry names a route, so the file is deployment configuration, never part of this
// repository. Without it (unset, unreadable or malformed) the gateway loads no manifest and serves
// no Console route: fail closed, with the reason logged.
import fs from "node:fs";
import { compileRouteProducts } from "./product-wall.mjs";
import { RATE_CLASSES } from "./ratelimit.mjs";

export const ROUTE_POLICY_SCHEMA = "omega-gateway-route-policy/v1";
export const ROUTE_POLICY_SETTING = "OMEGA_GATEWAY_ROUTE_POLICY_FILE";
const ROUTE_ID = /^(?:GET|POST|PUT|PATCH|DELETE) \/\S*$/;
const FIELDS = [
  "schemaVersion",
  "about",
  "products",
  "sessionOnly",
  "rateClasses",
  "triggerSignature",
];

function idList(value, name, { method } = {}) {
  if (!Array.isArray(value))
    throw new Error(`Route policy ${name} must be a list.`);
  const seen = new Set();
  for (const id of value) {
    if (typeof id !== "string" || !ROUTE_ID.test(id))
      throw new Error(`Route policy ${name} has an invalid route id.`);
    if (method && !id.startsWith(`${method} `))
      throw new Error(
        `Route policy ${name} lists a route that is not a ${method}.`,
      );
    if (seen.has(id))
      throw new Error(`Route policy ${name} lists a route twice.`);
    seen.add(id);
  }
  return Object.freeze(seen);
}

/** Strict: an unknown field, a malformed id or an unknown rate class fails the load. */
export function compileRoutePolicy(input) {
  if (input === null || typeof input !== "object" || Array.isArray(input))
    throw new Error("Route policy must be an object.");
  const keys = Object.keys(input);
  if (
    keys.length !== FIELDS.length ||
    !FIELDS.every((key) => Object.hasOwn(input, key))
  )
    throw new Error("Route policy has missing or unknown fields.");
  if (input.schemaVersion !== ROUTE_POLICY_SCHEMA)
    throw new Error("Unsupported route policy schema.");
  const products = compileRouteProducts(input.products);
  const sessionOnly = idList(input.sessionOnly, "sessionOnly");
  const triggerSignature = idList(input.triggerSignature, "triggerSignature", {
    method: "POST",
  });
  const rates = input.rateClasses;
  if (rates === null || typeof rates !== "object" || Array.isArray(rates))
    throw new Error("Route policy rateClasses must be an object.");
  idList(Object.keys(rates), "rateClasses");
  for (const rateClass of Object.values(rates))
    if (
      typeof rateClass !== "string" ||
      !Object.hasOwn(RATE_CLASSES, rateClass)
    )
      throw new Error("Route policy rateClasses names an unknown class.");
  return Object.freeze({
    products,
    sessionOnly,
    rateClasses: Object.freeze({ ...rates }),
    triggerSignature,
  });
}

/** `{ policy }`, or `{ policy: null, reason }` when the file is unset or refused. */
export function loadRoutePolicy(file) {
  if (!file)
    return { policy: null, reason: `${ROUTE_POLICY_SETTING} is not set` };
  let input;
  try {
    input = JSON.parse(fs.readFileSync(file, "utf8"));
  } catch {
    return {
      policy: null,
      reason: `${ROUTE_POLICY_SETTING} names a file that cannot be read as JSON`,
    };
  }
  try {
    return { policy: compileRoutePolicy(input) };
  } catch (error) {
    return { policy: null, reason: `route policy refused: ${error.message}` };
  }
}

const idOf = (route) => `${route.method} ${route.path}`;

/**
 * Checked against every manifest EE serves: a rate override must refine a `write` route. An entry
 * whose route the manifest does not list is harmless (that route is refused anyway) and is counted
 * in `unmatched` for the load's log line.
 */
export function checkPolicyAgainstManifest(policy, manifest) {
  const byId = new Map(manifest.routes.map((route) => [idOf(route), route]));
  let unmatched = 0;
  for (const [id, rateClass] of Object.entries(policy.rateClasses)) {
    const route = byId.get(id);
    if (route === undefined) {
      unmatched += 1;
      continue;
    }
    if (route.rate !== "write")
      throw new Error(
        `a ${rateClass} override must refine a write route, not ${route.rate}.`,
      );
  }
  for (const id of [...policy.sessionOnly, ...policy.triggerSignature])
    if (!byId.has(id)) unmatched += 1;
  return { unmatched };
}
