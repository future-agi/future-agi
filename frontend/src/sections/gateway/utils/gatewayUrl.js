import { gatewayPublishedPort, reachableGatewayUrl } from "./gatewayEndpoint";

// Where a client of ours sends its calls when no address is set.
export const HOSTED_GATEWAY_URL = "https://gateway.futureagi.com/v1";

export function resolveGatewayQuickstartUrl(gatewayBaseUrl, { isCloud } = {}) {
  const explicit =
    typeof gatewayBaseUrl === "string" ? gatewayBaseUrl.trim() : "";
  if (explicit) {
    if (isCloud === false) {
      return (
        reachableGatewayUrl(explicit, {
          hosted: false,
          deploymentModeConfirmed: true,
        }) || explicit
      );
    }
    return explicit;
  }
  if (isCloud) return HOSTED_GATEWAY_URL;
  const port = gatewayPublishedPort() || "8090";
  if (typeof window !== "undefined" && window.location?.hostname) {
    const protocol = window.location.protocol === "https:" ? "https:" : "http:";
    return `${protocol}//${window.location.hostname}:${port}/v1`;
  }
  return `http://localhost:${port}/v1`;
}
