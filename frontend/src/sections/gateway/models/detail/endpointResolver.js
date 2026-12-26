import { gatewayEndpoint } from "../../utils/gatewayEndpoint";
import { PLACEHOLDER_BASE_URL, trimBaseUrl } from "../../utils/snippetBaseUrl";

/**
 * Resolves the effective gateway endpoint object for model detail tabs from an
 * explicit gatewayEndpoint() result, deployment mode inputs, or a raw baseUrl.
 */
export function resolveModelEndpoint({
  endpoint,
  baseUrl,
  hosted,
  deploymentModeConfirmed,
} = {}) {
  if (endpoint && typeof endpoint === "object") {
    return endpoint;
  }
  if (hosted !== undefined || deploymentModeConfirmed !== undefined) {
    return gatewayEndpoint(baseUrl, {
      hosted,
      deploymentModeConfirmed: Boolean(deploymentModeConfirmed),
    });
  }
  const trimmed = trimBaseUrl(baseUrl);
  if (trimmed && trimmed !== PLACEHOLDER_BASE_URL) {
    return {
      kind: "configured",
      url: trimmed,
      configured: true,
      asReported: false,
      derived: false,
    };
  }
  return {
    kind: "placeholder",
    url: PLACEHOLDER_BASE_URL,
    configured: false,
    asReported: false,
    derived: false,
  };
}

export function isPlaceholderEndpoint(endpoint) {
  const url = trimBaseUrl(endpoint?.url);
  return !url || url === PLACEHOLDER_BASE_URL || !endpoint?.configured;
}
