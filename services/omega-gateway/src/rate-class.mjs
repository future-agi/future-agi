// Which rate class a route draws on, gateway classes included.
//
// The manifest names one of its own rate classes for every route, and its class lists are EE's,
// so a gateway-only class cannot be added there. The route policy's `rateClasses`
// (route-policy.mjs) is the one place a route draws on a gateway class instead of its manifest
// class (for example `sandbox-create`: the write bucket AND 30 creates a minute per workspace,
// ratelimit.mjs). Each loaded manifest is checked against it (route-policy.mjs): an override must
// refine a `write` route, or the manifest is refused and the gateway fails closed.
import { RATE_CLASSES } from "./ratelimit.mjs";

/** Throws when an override does not name a manifest write route and a known class. */
export function checkRouteRateClasses(
  manifest,
  overrides,
  classes = RATE_CLASSES,
) {
  for (const [id, rateClass] of Object.entries(overrides)) {
    const route = manifest.routes.find(
      (entry) => `${entry.method} ${entry.path}` === id,
    );
    if (route === undefined)
      throw new Error(`Rate override ${id} names no manifest route.`);
    if (route.rate !== "write")
      throw new Error(
        `Rate override ${id} must refine a write route, not ${route.rate}.`,
      );
    if (!Object.hasOwn(classes, rateClass))
      throw new Error(
        `Rate override ${id} names an unknown class ${rateClass}.`,
      );
  }
}

/** The class a matched route's requests are limited by (`overrides`: the route policy's `rateClasses`). */
export function rateClassOf(route, overrides = {}) {
  return overrides[`${route.method} ${route.path}`] ?? route.rate;
}
