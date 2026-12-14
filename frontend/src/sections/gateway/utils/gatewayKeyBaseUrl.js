export const PLACEHOLDER_GATEWAY_BASE_URL = "https://YOUR_GATEWAY_URL/v1";

export const PLACEHOLDER_GATEWAY_BASE_URL_NOTE =
  "Set AGENTCC_GATEWAY_PUBLIC_URL to show your gateway's public URL, or replace https://YOUR_GATEWAY_URL/v1 with your gateway's address before running requests.";

const IN_CLUSTER_SUFFIXES = [".svc", ".cluster.local", ".internal", ".local"];

function normalizeHost(hostname) {
  return String(hostname || "")
    .toLowerCase()
    .replace(/\.$/, "")
    .replace(/^\[|\]$/g, "");
}

export function isLoopbackHost(hostname) {
  const host = normalizeHost(hostname);
  return (
    host === "localhost" ||
    host.endsWith(".localhost") ||
    /^127\./.test(host) ||
    host === "::1" ||
    /^::ffff:7f[0-9a-f]{2}:/.test(host)
  );
}

function isInClusterHost(host) {
  if (!host.includes(".") && !host.includes(":")) return true;
  return IN_CLUSTER_SUFFIXES.some((suffix) => host.endsWith(suffix));
}

function withOpenAIV1(rawUrl) {
  const trimmed = String(rawUrl || "").trim().replace(/\/+$/, "");
  if (!trimmed) return "";
  return trimmed.endsWith("/v1") ? trimmed : `${trimmed}/v1`;
}

/**
 * Resolve the OpenAI-compatible gateway Base URL shown in the key-creation dialog.
 *
 * On a self-hosted local install where the console itself is served from a
 * loopback host (localhost / 127.0.0.1 / ::1), a loopback gateway URL such as
 * http://localhost:8090 is treated as configured so users get a working URL
 * instead of a placeholder. Otherwise, non-public/missing URLs fall back to
 * PLACEHOLDER_GATEWAY_BASE_URL with a note naming AGENTCC_GATEWAY_PUBLIC_URL.
 */
export function resolveGatewayKeyBaseUrl(
  baseUrl,
  { hosted = false, pageHostname } = {},
) {
  const currentHost =
    pageHostname !== undefined
      ? pageHostname
      : typeof window !== "undefined"
        ? window.location?.hostname
        : "";
  const candidate = withOpenAIV1(baseUrl);
  if (candidate) {
    try {
      const parsed = new URL(candidate);
      if (["http:", "https:"].includes(parsed.protocol)) {
        const host = normalizeHost(parsed.hostname);
        if (host && host !== "your_gateway_url") {
          if (isLoopbackHost(host)) {
            if (!hosted && isLoopbackHost(currentHost)) {
              return { kind: "configured", url: candidate, note: null };
            }
          } else if (hosted || !isInClusterHost(host)) {
            return { kind: "configured", url: candidate, note: null };
          }
        }
      }
    } catch {
      // fall through to placeholder
    }
  }
  return {
    kind: "placeholder",
    url: PLACEHOLDER_GATEWAY_BASE_URL,
    note: PLACEHOLDER_GATEWAY_BASE_URL_NOTE,
  };
}
