// The gateway Endpoint: the address applications send requests to, as the
// Overview's Endpoint row and Settings > General both show it.
//
// - The configured public gateway URL when a reader could call it
//   (snippetBaseUrl's "configured"): the platform sends it as the gateway's
//   base_url, built from AGENTCC_GATEWAY_PUBLIC_URL. Shown as it is, without
//   a trailing slash.
// - On a confirmed self-hosted deployment without one, the platform reports
//   its own default instead: http://localhost:8090 (agentcc/services/
//   gateway_client.py), or an in-cluster name. That is where the gateway is
//   from inside the install, not where a browser reaches it: the Standalone
//   e2e stack, for one, publishes the gateway on host port 28090. The gateway
//   is served on its own published port, not behind the console's origin
//   (nginx serves only the UI), so the address is derived (DERIVED_ENDPOINT_
//   NOTE) as: this page's protocol and host name (window.location), the
//   gateway's published port, and the reported path (/v1). The published
//   port is the install's AGENTCC_GATEWAY_PORT, which the container writes
//   into the runtime config (frontend/docker-entrypoint.sh); without it, the
//   port of a reported loopback address, which is the published port on the
//   machine the console runs on. An in-cluster address names an internal
//   port, so without a published port it is not derived.
// - When nothing is derived, or deriving changes nothing, the address the
//   gateway reports, said to be as reported (REPORTED_ENDPOINT_NOTE).
// - Otherwise the placeholder (snippetBaseUrl's "placeholder" or
//   "unavailable"), which the page labels as one. Hosted and unconfirmed
//   deployments never derive an address.
import { reportedBaseUrl } from "../overview/quickstart";
import { snippetBaseUrl, trimBaseUrl } from "./snippetBaseUrl";

export const REPORTED_ENDPOINT_NOTE =
  "As reported by the gateway. It may answer only on the gateway's own machine or network; if your applications reach it at another address, use that one.";

export const DERIVED_ENDPOINT_NOTE =
  "Worked out from this page's address and the gateway's published port, because no public gateway URL is configured. If your applications reach the gateway at another address, use that one.";

// The gateway's published host port from the runtime config (/config.js), as
// a string; "" when it is unset or not a port number.
export function gatewayPublishedPort() {
  const runtime =
    (typeof window !== "undefined" && window.__FUTURE_AGI_CONFIG__) || {};
  const value = String(runtime.AGENTCC_GATEWAY_PORT ?? "").trim();
  if (!/^\d{1,5}$/.test(value)) return "";
  const port = Number(value);
  return port >= 1 && port <= 65535 ? String(port) : "";
}

// The address a browser on this page reaches the gateway at, or "" when it
// cannot be worked out (see the rule above).
function derivedBaseUrl(reported, { location, publishedPort }) {
  if (!reported || !location) return "";
  if (!["http:", "https:"].includes(location.protocol)) return "";
  if (!location.hostname) return "";
  let parsed;
  try {
    parsed = new URL(reported);
  } catch {
    return "";
  }
  // Without a published port nothing is derived: the reported port is the
  // gateway's port inside the install, which a browser on another machine
  // does not reach (a page on this machine reaches the reported loopback
  // address as it is).
  const port = publishedPort;
  if (!port || !parsed.hostname) return "";
  try {
    const url = new URL(`${location.protocol}//${location.hostname}`);
    url.port = port;
    url.pathname = parsed.pathname;
    return trimBaseUrl(url.href);
  } catch {
    return "";
  }
}

const browserDefaults = () => ({
  location: typeof window !== "undefined" ? window.location : undefined,
  publishedPort: gatewayPublishedPort(),
});

/**
 * The gateway address a user calls from this browser, whatever the
 * deployment mode is known to be: the one rule every page that shows the
 * gateway's address (the Overview Endpoint and quickstart, Settings >
 * General, request examples, the MCP endpoints, client installs and
 * virtual-server URLs) builds it with.
 *  - A reported address a reader can call (not loopback, not in-cluster), or
 *    any address on a hosted deployment: as it is, trimmed.
 *  - Otherwise the address derived from this page and the gateway's published
 *    port, when it can be worked out.
 *  - Otherwise the reported address, trimmed. "" when none is reported.
 * `location` and `publishedPort` default to window.location and the runtime
 * config.
 */
export function reachableGatewayUrl(
  baseUrl,
  { hosted, deploymentModeConfirmed, location, publishedPort } = {},
) {
  const reported = reportedBaseUrl(baseUrl);
  if (!reported) return trimBaseUrl(baseUrl);
  // Hosted, or the mode not yet read (it reads as self-hosted until then):
  // the reported address as it is.
  if (hosted === true || deploymentModeConfirmed === false) return reported;
  const callable = snippetBaseUrl(reported, {
    hosted: false,
    deploymentModeConfirmed: true,
  });
  if (callable.kind === "configured") return callable.url;
  const defaults = browserDefaults();
  return (
    derivedBaseUrl(reported, {
      location: location === undefined ? defaults.location : location,
      publishedPort:
        publishedPort === undefined ? defaults.publishedPort : publishedPort,
    }) || reported
  );
}

/**
 * { kind, url, configured, asReported, derived }
 *  - kind: snippetBaseUrl's kind for this address, or "derived".
 *  - url: the address to show (the placeholder when none is known).
 *  - configured: url is a real address, not the placeholder.
 *  - asReported: url is the gateway's own report, not a confirmed public one.
 *  - derived: url was worked out from the page address and published port.
 * `location` and `publishedPort` default to window.location and the runtime
 * config.
 */
export function gatewayEndpoint(
  baseUrl,
  { hosted, deploymentModeConfirmed = false, location, publishedPort } = {},
) {
  const base = snippetBaseUrl(baseUrl, { hosted, deploymentModeConfirmed });
  const reported = base.kind === "placeholder" ? reportedBaseUrl(baseUrl) : "";
  const reachable = reported
    ? reachableGatewayUrl(reported, {
        hosted,
        deploymentModeConfirmed,
        location,
        publishedPort,
      })
    : "";
  if (reachable && reachable !== reported) {
    return {
      kind: "derived",
      url: reachable,
      configured: true,
      asReported: false,
      derived: true,
    };
  }
  return {
    kind: base.kind,
    url: reported || base.url,
    configured: base.kind === "configured" || Boolean(reported),
    asReported: Boolean(reported),
    derived: false,
  };
}

/**
 * The base URL a copy-ready request is built on (a model's API tab, the Auto
 * routing example, a fresh key's first request): snippetBaseUrl's { kind,
 * url }, except that on a confirmed self-hosted deployment with no public
 * gateway URL, the address derived from this page and the gateway's published
 * port takes the placeholder's place (kind "configured"), as on the Overview.
 */
export function requestBaseUrl(baseUrl, options = {}) {
  const endpoint = gatewayEndpoint(baseUrl, options);
  if (endpoint.derived) return { kind: "configured", url: endpoint.url };
  if (
    endpoint.asReported &&
    options.hosted === false &&
    options.deploymentModeConfirmed === true
  ) {
    const defaults = browserDefaults();
    const derived = derivedBaseUrl(endpoint.url, {
      location:
        options.location === undefined ? defaults.location : options.location,
      publishedPort:
        options.publishedPort === undefined
          ? defaults.publishedPort
          : options.publishedPort,
    });
    if (derived && derived === endpoint.url) {
      return { kind: "configured", url: endpoint.url };
    }
    const loc =
      options.location === undefined ? defaults.location : options.location;
    const isLoopback = (host) => {
      const h = String(host || "").toLowerCase();
      return h === "localhost" || h === "127.0.0.1" || h === "::1" || h === "[::1]";
    };
    try {
      const parsedEndpoint = new URL(endpoint.url);
      if (loc?.hostname && isLoopback(loc.hostname) && isLoopback(parsedEndpoint.hostname)) {
        return { kind: "configured", url: endpoint.url };
      }
    } catch {
      // Fall back to placeholder below if URL cannot be parsed.
    }
  }
  return snippetBaseUrl(baseUrl, options);
}
