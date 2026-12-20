import { gatewayPublishedPort, reachableGatewayUrl } from "./gatewayEndpoint";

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
  if (isCloud) return "https://gateway.futureagi.com/v1";
  const port = gatewayPublishedPort() || "8090";
  if (typeof window !== "undefined" && window.location?.hostname) {
    const protocol = window.location.protocol === "https:" ? "https:" : "http:";
    return `${protocol}//${window.location.hostname}:${port}/v1`;
  }
  return `http://localhost:${port}/v1`;
}
