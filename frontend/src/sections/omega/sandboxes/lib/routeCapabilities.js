const GATEWAY_REFUSAL_CODES = new Set([
  "route_not_in_manifest",
  "path_refused",
  "route_not_allowed",
  "host_delegation_scope_denied",
]);

/**
 * True when an error reflects an embedded gateway policy refusal (such as
 * 403 route_not_in_manifest or host_delegation_scope_denied) rather than a
 * transient runtime failure.
 */
export function isRouteRefusedByGateway(err) {
  if (!err || typeof err !== "object") return false;
  const candidates = [
    err.code,
    err.reason,
    err.detail?.reason,
    err.detail?.code,
    err.data?.reason,
    err.data?.code,
  ];
  if (candidates.some((value) => GATEWAY_REFUSAL_CODES.has(value))) {
    return true;
  }
  if (err.status === 403) {
    const message = String(err.message || "");
    if (
      /route_not_in_manifest|path_refused|route_not_allowed|host_delegation_scope_denied/i.test(
        message,
      )
    ) {
      return true;
    }
  }
  return false;
}

/**
 * True unless server capabilities explicitly disable a sandbox route or feature.
 */
export function isSandboxRouteEnabled(caps, featureKey) {
  if (!caps || typeof caps !== "object" || !featureKey) return true;
  if (caps.features && caps.features[featureKey] === false) return false;
  if (caps.routes && caps.routes[featureKey] === false) return false;
  if (caps[featureKey] === false) return false;
  return true;
}

export function gatewayRefusalCopy(featureLabel) {
  return `${featureLabel} is not offered through this deployment's gateway.`;
}
