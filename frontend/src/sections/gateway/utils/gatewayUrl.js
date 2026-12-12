export function resolveGatewayQuickstartUrl(gatewayBaseUrl, { isCloud } = {}) {
  const explicit =
    typeof gatewayBaseUrl === "string" ? gatewayBaseUrl.trim() : "";
  if (explicit) return explicit;
  if (isCloud) return "https://gateway.futureagi.com/v1";
  if (typeof window !== "undefined" && window.location?.hostname) {
    const protocol = window.location.protocol === "https:" ? "https:" : "http:";
    return `${protocol}//${window.location.hostname}:8090/v1`;
  }
  return "http://localhost:8090/v1";
}
