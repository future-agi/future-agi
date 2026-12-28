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
 * Capabilities that a deployment may well not have: persistent volumes, whose
 * routes are outside the embedded gateway's console route manifest, and the
 * live terminal, which needs an address of the server that a browser can
 * reach. They are opt-in: a control for one is offered only when
 * the server's caps reply explicitly reports it supported (`caps.pty === true`,
 * or the same key set to true under `caps.features` / `caps.routes`). Missing,
 * unknown, or any explicit `false` means not supported, so the console never
 * sends a request the gateway would refuse.
 */
export const OPT_IN_SANDBOX_CAPABILITIES = Object.freeze([
  "pty",
  "volumes",
  // Commands that go on without the page (api/keptCommands.js).
  "backgroundCommands",
]);

const OPT_IN = new Set(OPT_IN_SANDBOX_CAPABILITIES);

/** The `sandboxRoutes` keys each opt-in capability guards. */
export const OPT_IN_CAPABILITY_ROUTES = Object.freeze({
  pty: Object.freeze(["channelToken"]),
  volumes: Object.freeze(["volumes"]),
  backgroundCommands: Object.freeze(["commands", "commandOutput"]),
});

/** Short copy shown in place of a control whose capability is not supported. */
export const UNSUPPORTED_CAPABILITY_COPY = Object.freeze({
  pty: "Live terminal sessions are not available in this deployment.",
  volumes: "Persistent volumes are not available in this deployment.",
});

/** The words where there is no live terminal, with the server's own reason when it gives one. */
export function noLiveTerminalText(caps) {
  const reason = caps?.ptyUnavailableReason;
  return typeof reason === "string" && reason.trim()
    ? `${UNSUPPORTED_CAPABILITY_COPY.pty} ${reason.trim()}`
    : UNSUPPORTED_CAPABILITY_COPY.pty;
}

function capabilityValues(caps, featureKey) {
  return [
    caps.features?.[featureKey],
    caps.routes?.[featureKey],
    caps[featureKey],
  ];
}

/**
 * Whether a sandbox route or feature may be offered.
 *
 * - Opt-in capabilities (`OPT_IN_SANDBOX_CAPABILITIES`): true only when caps
 *   explicitly report `true` and nothing reports `false`.
 * - Every other key (routes in the console manifest): true unless caps
 *   explicitly report `false`.
 */
export function isSandboxRouteEnabled(caps, featureKey) {
  if (!featureKey) return true;
  const optIn = OPT_IN.has(featureKey);
  if (!caps || typeof caps !== "object") return !optIn;
  const values = capabilityValues(caps, featureKey);
  if (values.some((value) => value === false)) return false;
  if (optIn) return values.some((value) => value === true);
  return true;
}

export function gatewayRefusalCopy(featureLabel) {
  return `${featureLabel} is not offered through this deployment's gateway.`;
}
