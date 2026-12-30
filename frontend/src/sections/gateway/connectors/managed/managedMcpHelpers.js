import {
  clientInstalls,
  isPlaceholderGatewayUrl,
} from "../../mcp/connect/clientInstalls";
import { mcpEndpoint, SLUG_PATTERN } from "../../mcp/virtual/virtualServers";
import { PLACEHOLDER_BASE_URL } from "../../utils/snippetBaseUrl";

const FALLBACK_ORIGIN = "https://gateway.invalid";

export const POSTURE_BADGES = {
  platform_key: {
    label: "Managed by Future AGI",
    icon: "solar:shield-check-bold",
    accent: "primary",
    detail: "Future AGI manages credentials and routing for this MCP server.",
  },
  platform_oauth: {
    label: "Managed by Future AGI",
    icon: "solar:shield-check-bold",
    accent: "primary",
    detail: "Future AGI manages OAuth sign-in, token refresh, and tool routing.",
  },
  dcr: {
    label: "Served through Future AGI",
    icon: "solar:cloud-check-linear",
    accent: "info",
    detail: "Registered dynamically and served through your Future AGI gateway.",
  },
  no_auth: {
    label: "Served through Future AGI",
    icon: "solar:cloud-check-linear",
    accent: "info",
    detail: "Zero-key connector served through your Future AGI gateway.",
  },
  org_oauth: {
    label: "Your credentials, served through Future AGI",
    icon: "solar:lock-keyhole-bold",
    accent: "neutral",
    detail: "Uses your organization's OAuth app, guarded and served by Future AGI.",
  },
  api_key: {
    label: "Your credentials, served through Future AGI",
    icon: "solar:key-minimalistic-linear",
    accent: "neutral",
    detail: "Encrypted in Future AGI's vault and served through your gateway.",
  },
};

export function postureMeta(posture) {
  return POSTURE_BADGES[posture] || POSTURE_BADGES.platform_oauth;
}

export function connectionStatusMeta(state, gatewaySynced = true) {
  if (gatewaySynced === false || state === "not_synced") {
    return {
      tone: "warning",
      label: "Saved, waiting for gateway",
    };
  }
  if (state === "needs_sign_in") {
    return {
      tone: "warning",
      label: "Needs sign-in",
    };
  }
  if (state === "disabled") {
    return {
      tone: "neutral",
      label: "Disabled",
    };
  }
  return {
    tone: "healthy",
    label: "Connected",
  };
}

export function resolvePerAppEndpointUrl({ endpoint, baseUrl, appId }) {
  const slug = endpoint?.slug || appId;
  if (
    typeof endpoint?.url === "string" &&
    endpoint.url.trim() &&
    endpoint.url.includes("/mcp/v/")
  ) {
    return endpoint.url.trim();
  }
  const originBase =
    typeof baseUrl === "string" && baseUrl.trim()
      ? baseUrl.trim()
      : PLACEHOLDER_BASE_URL;
  return (
    mcpEndpoint(originBase, slug) ||
    `${PLACEHOLDER_BASE_URL.replace(/\/v1$/, "")}/mcp/v/${slug}`
  );
}

function safeOriginFromEndpoint(endpointUrl, baseUrl) {
  for (const candidate of [endpointUrl, baseUrl]) {
    if (!candidate) continue;
    try {
      const parsed = new URL(String(candidate));
      if (
        ["https:", "http:"].includes(parsed.protocol) &&
        !isPlaceholderGatewayUrl(parsed.origin)
      ) {
        return parsed.origin;
      }
    } catch {
      // try next candidate
    }
  }
  return null;
}

export function buildManagedClientInstallMap({
  endpointUrl,
  baseUrl,
  slug,
  clientOAuthEnabled = true,
}) {
  const origin = safeOriginFromEndpoint(endpointUrl, baseUrl);
  const effectiveOrigin = origin || FALLBACK_ORIGIN;
  const safeSlug = SLUG_PATTERN.test(String(slug || ""))
    ? String(slug)
    : "connector";
  const rows = clientInstalls(effectiveOrigin, safeSlug, {
    clientOAuth: clientOAuthEnabled !== false,
  });

  const byId = new Map();
  for (const row of rows) {
    const rewrittenSnippet =
      !origin && row.snippet
        ? row.snippet.replaceAll(
            `${FALLBACK_ORIGIN}/mcp/v/${safeSlug}`,
            endpointUrl,
          )
        : row.snippet;
    byId.set(row.id, {
      ...row,
      endpoint: endpointUrl,
      snippet: rewrittenSnippet,
      deepLink: origin ? row.deepLink : undefined,
      isPlaceholder: !origin,
    });
  }

  const omegaRow = byId.get("omega");
  const jsonBlock = JSON.stringify(
    {
      mcpServers: {
        [safeSlug]: {
          url: endpointUrl,
          headers: {
            Authorization: "Bearer ${env:FUTUREAGI_KEY}",
          },
        },
      },
    },
    null,
    2,
  );
  const cliCommand = omegaRow?.snippet || "";
  byId.set("json-cli", {
    id: "json-cli",
    name: "JSON & Omega CLI",
    endpoint: endpointUrl,
    format: "code",
    snippet: cliCommand
      ? `# Omega CLI\n${cliCommand}\n\n# Standard MCP JSON config\n${jsonBlock}`
      : jsonBlock,
    note:
      omegaRow?.note ||
      "Use the Omega CLI command or paste the JSON config into any Streamable HTTP MCP client.",
    docs: null,
    isPlaceholder: !origin,
  });

  return byId;
}

export const PERSONAL_TOOL_RUN_NOTE =
  "Test runs use shared accounts. Run this tool from your connected client.";
