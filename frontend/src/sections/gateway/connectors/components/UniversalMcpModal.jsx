import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import ButtonBase from "@mui/material/ButtonBase";
import DialogContent from "@mui/material/DialogContent";
import Alert from "@mui/material/Alert";
import DialogTitle from "@mui/material/DialogTitle";
import FormControl from "@mui/material/FormControl";
import InputLabel from "@mui/material/InputLabel";
import MenuItem from "@mui/material/MenuItem";
import Select from "@mui/material/Select";
import Tab from "@mui/material/Tab";
import Tabs from "@mui/material/Tabs";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { alpha, useTheme } from "@mui/material/styles";

import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";

import { GATEWAY_MONO } from "../../utils/fonts";
import { API_KEY_ENV } from "../../models/snippets";
import { PLACEHOLDER_BASE_URL } from "../../utils/snippetBaseUrl";
import {
  listVirtualServerOptions,
  resolveEffectiveMcpEndpoint,
} from "./universalMcpExposure";

export { listVirtualServerOptions, resolveEffectiveMcpEndpoint };

const PLACEHOLDER_MCP_ORIGIN = PLACEHOLDER_BASE_URL.replace(/\/v1\/?$/, "");

const CLIENT_TABS = [
  { id: "claude-code", label: "Claude Code" },
  { id: "cursor", label: "Cursor" },
  { id: "windsurf", label: "Windsurf" },
  { id: "vscode", label: "VS Code" },
  { id: "omega-cli", label: "Omega CLI" },
  { id: "sdk", label: "Python / TS SDK" },
];

export function buildMcpEndpointUrl(
  baseUrl,
  virtualServerSlug = "",
) {
  const raw =
    typeof baseUrl === "string"
      ? baseUrl
      : typeof baseUrl?.url === "string"
        ? baseUrl.url
        : "";
  const clean = (raw.trim() || PLACEHOLDER_MCP_ORIGIN)
    .replace(/\/+$/, "")
    .replace(/\/v1$/i, "")
    .replace(/\/mcp(?:\/v\/[^/]+|\/universal)?$/i, "");
  const slug =
    typeof virtualServerSlug === "string" ? virtualServerSlug.trim() : "";
  if (slug) {
    return `${clean}/mcp/v/${encodeURIComponent(slug)}`;
  }
  return `${clean}/mcp`;
}

// The gateway's OAuth 2.1 authorization server publishes its endpoints in
// RFC 8414 metadata (agentcc/mcp_oauth/metadata.py). Only https/http URLs
// are used, so nothing else is pasted into a shell command.
const httpUrl = (value) => {
  if (typeof value !== "string" || !value.trim()) return "";
  try {
    const url = new URL(value.trim());
    return ["https:", "http:"].includes(url.protocol) &&
      !/["'`$\\\s]/.test(value.trim())
      ? value.trim()
      : "";
  } catch {
    return "";
  }
};

export function omegaOAuthEndpoints(oauth) {
  const metadata = oauth?.metadata;
  const authorize = httpUrl(metadata?.authorization_endpoint);
  const token = httpUrl(metadata?.token_endpoint);
  if (!authorize || !token) return null;
  return {
    authorize,
    token,
    registration: httpUrl(metadata?.registration_endpoint),
  };
}

// A registered client ID (RFC 7591 random string, or a client ID metadata
// document URL) is pasted into a quoted shell argument: refuse anything that
// could leave the quotes or expand (no `!`: shell history expansion).
const CLIENT_ID_PATTERN = /^[A-Za-z0-9._~:/?#@&*+,;=%-]{1,512}$/;

export function validOmegaClientId(value) {
  const trimmed = typeof value === "string" ? value.trim() : "";
  return CLIENT_ID_PATTERN.test(trimmed) ? trimmed : "";
}

export const OMEGA_OAUTH_METADATA_LOADING =
  "# Loading this gateway's OAuth server metadata…";

export const OMEGA_OAUTH_METADATA_NOTE =
  "# Omega CLI OAuth needs this gateway's OAuth server metadata, which could not be loaded. Use the API Key / Scoped Token option, or ask your gateway administrator for the authorize URL, token URL and an OAuth client ID.";

export function omegaOAuthClientIdNote(registrationEndpoint) {
  const where = registrationEndpoint
    ? `register a client with a loopback redirect URI at ${registrationEndpoint} (OAuth dynamic client registration) or ask your gateway administrator for one`
    : "ask your gateway administrator for one";
  return `# Omega CLI OAuth needs an OAuth client ID: ${where}, then enter it above to get the command.`;
}

export function buildUniversalClientSnippet({
  clientId,
  mcpUrl,
  authMode = "token",
  oauth = null,
}) {
  const isOAuth = authMode === "oauth";
  const serverName = "future-agi-mcp";

  if (clientId === "claude-code") {
    if (isOAuth) {
      return `# OAuth 2.1 login (when gateway OAuth is enabled)
claude mcp add --transport http ${serverName} "${mcpUrl}"`;
    }
    return `# Scoped Gateway API Key (Authorization: Bearer)
claude mcp add --transport http ${serverName} "${mcpUrl}" \\
  --header "Authorization: Bearer \${${API_KEY_ENV}}"`;
  }

  if (clientId === "cursor") {
    const config = {
      mcpServers: {
        [serverName]: isOAuth
          ? {
              url: mcpUrl,
              transport: "streamable-http",
              auth: { type: "oauth2" },
            }
          : {
              url: mcpUrl,
              transport: "streamable-http",
              headers: {
                Authorization: `Bearer \${env:${API_KEY_ENV}}`,
              },
            },
      },
    };
    return `// ~/.cursor/mcp.json\n${JSON.stringify(config, null, 2)}`;
  }

  if (clientId === "windsurf") {
    const config = {
      mcpServers: {
        [serverName]: isOAuth
          ? {
              serverUrl: mcpUrl,
              transport: "streamable-http",
              oauth: true,
            }
          : {
              serverUrl: mcpUrl,
              transport: "streamable-http",
              headers: {
                Authorization: `Bearer \${env:${API_KEY_ENV}}`,
              },
            },
      },
    };
    return `// ~/.codeium/windsurf/mcp_config.json\n${JSON.stringify(config, null, 2)}`;
  }

  if (clientId === "vscode") {
    const config = {
      servers: {
        [serverName]: isOAuth
          ? {
              type: "http",
              url: mcpUrl,
            }
          : {
              type: "http",
              url: mcpUrl,
              headers: {
                Authorization: "Bearer ${input:agentccApiKey}",
              },
            },
      },
    };
    return `// .vscode/mcp.json\n${JSON.stringify(config, null, 2)}`;
  }

  if (clientId === "omega-cli") {
    if (isOAuth) {
      // Omega CLI 1.0.1 only signs in to a server that was added with its
      // OAuth endpoints and client; `omega mcp login` alone refuses with
      // "server has no OAuth configuration".
      const endpoints = omegaOAuthEndpoints(oauth);
      const omegaClientId = validOmegaClientId(oauth?.clientId);
      if (!endpoints) {
        return oauth?.loading
          ? OMEGA_OAUTH_METADATA_LOADING
          : OMEGA_OAUTH_METADATA_NOTE;
      }
      if (!omegaClientId) {
        return omegaOAuthClientIdNote(endpoints.registration);
      }
      return `# Sign in with the gateway's OAuth 2.1 server & mount connected tools
omega mcp add ${serverName} --url "${mcpUrl}" \\
  --oauth-authorize "${endpoints.authorize}" \\
  --oauth-token "${endpoints.token}" \\
  --oauth-client-id "${omegaClientId}" \\
  --oauth-resource "${mcpUrl}"
omega mcp login ${serverName}
omega mcp test ${serverName}`;
    }
    return `# Use a scoped gateway API key with Omega CLI
export ${API_KEY_ENV}="sk-agentcc-..."
omega mcp add ${serverName} --url "${mcpUrl}" --auth-token-env ${API_KEY_ENV}
omega mcp test ${serverName}`;
  }

  // Python / TS SDK
  if (isOAuth) {
    return `# Python (Streamable HTTP MCP client)
from futureagi.mcp import UniversalMCPClient

client = UniversalMCPClient(
    url="${mcpUrl}",
    auth="oauth",
)
tools = await client.list_tools()

// TypeScript
import { createUniversalMcpClient } from "@future-agi/gateway-sdk";
const mcp = createUniversalMcpClient({ url: "${mcpUrl}", auth: "oauth" });`;
  }

  return `# Python (Streamable HTTP MCP client)
import os
from futureagi.mcp import UniversalMCPClient

client = UniversalMCPClient(
    url="${mcpUrl}",
    api_key=os.environ["${API_KEY_ENV}"],
)
tools = await client.list_tools()

// TypeScript
import { createUniversalMcpClient } from "@future-agi/gateway-sdk";
const mcp = createUniversalMcpClient({
  url: "${mcpUrl}",
  apiKey: process.env.${API_KEY_ENV},
});`;
}

export default function UniversalMcpModal({
  open,
  onClose,
  baseUrl,
  personalCount = 0,
  workspaceCount = 0,
  personalTools = 0,
  workspaceTools = 0,
  hasUnknownInventoryTools = false,
  mcpConfig = null,
  mcpConfigLoading = false,
  mcpConfigError = false,
  clientOAuthEnabled = false,
  oauthMetadata = null,
  oauthMetadataLoading = false,
  gatewayKeys = [],
  connectedApps = [],
  virtualServersEnabled = true,
  onCreateVirtualServer = null,
}) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  const [authMode, setAuthMode] = useState("token");
  const [clientTab, setClientTab] = useState("claude-code");
  const [selectedKeyId, setSelectedKeyId] = useState("");
  const [selectedVirtualSlug, setSelectedVirtualSlug] = useState("");
  const [copiedKey, setCopiedKey] = useState(null);
  const [omegaClientId, setOmegaClientId] = useState("");

  const hasGatewayConfig = Boolean(mcpConfig && typeof mcpConfig === "object");

  const resolvedEndpoint = useMemo(() => {
    if (!hasGatewayConfig) return null;
    return resolveEffectiveMcpEndpoint({
      mcpConfig,
      selectedKeyId,
      selectedVirtualSlug,
      connectedApps,
    });
  }, [
    hasGatewayConfig,
    mcpConfig,
    selectedKeyId,
    selectedVirtualSlug,
    connectedApps,
  ]);

  const activeVirtualSlug =
    resolvedEndpoint?.mode === "virtual_endpoint"
      ? resolvedEndpoint.virtualServer?.slug || ""
      : "";

  const mcpUrl = useMemo(
    () => buildMcpEndpointUrl(baseUrl, activeVirtualSlug),
    [baseUrl, activeVirtualSlug],
  );

  const inventoryTools = personalTools + workspaceTools;

  const inventorySummary = useMemo(() => {
    const toolsText = hasUnknownInventoryTools
      ? "unknown tools"
      : `${inventoryTools.toLocaleString()} ${inventoryTools === 1 ? "tool" : "tools"}`;
    return `Connected inventory: ${personalCount} Personal + ${workspaceCount} Workspace apps · ${toolsText}`;
  }, [personalCount, workspaceCount, inventoryTools, hasUnknownInventoryTools]);

  const exposedTools = hasGatewayConfig
    ? (resolvedEndpoint?.effectiveTools ?? null)
    : null;

  const exposureSummary = useMemo(() => {
    if (!hasGatewayConfig) {
      if (mcpConfigLoading) {
        return "Loading effective exposure at /mcp…";
      }
      return mcpConfigError
        ? "Effective exposure unknown (gateway config unavailable)"
        : "Effective exposure unknown at /mcp";
    }
    const toolsText =
      exposedTools === null
        ? "unknown tools"
        : `${exposedTools.toLocaleString()} ${exposedTools === 1 ? "tool" : "tools"}`;
    const mode = resolvedEndpoint?.mode;
    const vs = resolvedEndpoint?.virtualServer;
    if (mode === "virtual_endpoint" && vs) {
      return `Exposes ${toolsText} at /mcp/v/${vs.slug}`;
    }
    if (mode === "key_bound" && vs) {
      return `Exposes ${toolsText} at /mcp via ${vs.slug} (key-bound)`;
    }
    if (mode === "org_default" && vs) {
      return `Exposes ${toolsText} at /mcp via ${vs.slug} (org default)`;
    }
    if (exposedTools === 0) {
      return "Exposes 0 tools at /mcp";
    }
    return `Exposes ${toolsText} at /mcp`;
  }, [
    hasGatewayConfig,
    mcpConfigLoading,
    mcpConfigError,
    resolvedEndpoint,
    exposedTools,
  ]);

  const effectiveAuthMode = clientOAuthEnabled ? authMode : "token";

  const snippet = useMemo(
    () =>
      buildUniversalClientSnippet({
        clientId: clientTab,
        mcpUrl,
        authMode: effectiveAuthMode,
        oauth: {
          metadata: oauthMetadata,
          clientId: omegaClientId,
          loading: oauthMetadataLoading,
        },
      }),
    [
      clientTab,
      mcpUrl,
      effectiveAuthMode,
      oauthMetadata,
      omegaClientId,
      oauthMetadataLoading,
    ],
  );
  const showOmegaClientId =
    clientTab === "omega-cli" &&
    effectiveAuthMode === "oauth" &&
    Boolean(omegaOAuthEndpoints({ metadata: oauthMetadata }));
  const omegaClientIdInvalid =
    omegaClientId.trim() !== "" && !validOmegaClientId(omegaClientId);

  const copyText = async (key, text) => {
    try {
      if (navigator?.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
      }
      setCopiedKey(key);
      window.setTimeout(() => {
        setCopiedKey((curr) => (curr === key ? null : curr));
      }, 1800);
    } catch {
      setCopiedKey(null);
    }
  };

  return (
    <ClosableDialog
      open={open}
      onClose={onClose}
      closeLabel="Close Universal MCP modal"
      maxWidth="md"
      fullWidth
      PaperProps={{
        "data-testid": "universal-mcp-modal",
        sx: {
          borderRadius: 2,
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
          backgroundImage: "none",
          mx: { xs: 1.5, sm: 3 },
          width: { xs: "calc(100% - 24px)", sm: "100%" },
          maxHeight: "90vh",
        },
      }}
    >
      <DialogTitle
        sx={{
          display: "flex",
          alignItems: "flex-start",
          justifyContent: "space-between",
          gap: 1.5,
          pb: 1.5,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Box sx={{ minWidth: 0 }}>
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              flexWrap: "wrap",
              gap: 1,
              mb: 0.5,
            }}
          >
            <Typography variant="h6" fontWeight={600} color="text.primary">
              Connect via Universal MCP
            </Typography>
            <Box
              component="span"
              sx={{
                px: 0.9,
                py: 0.2,
                borderRadius: 99,
                typography: "s3",
                fontWeight: 600,
                border: "1px solid",
                borderColor: "status.neutral.border",
                bgcolor: "status.neutral.bg",
                color: "status.neutral.fg",
              }}
            >
              Streamable HTTP · /mcp
            </Box>
          </Box>
          <Typography variant="body2" color="text.secondary">
            Access every connected app across Claude Code, Cursor, Windsurf, VS
            Code, Omega CLI, and SDKs through one unified MCP endpoint.
          </Typography>
        </Box>
      </DialogTitle>

      <DialogContent
        sx={{
          display: "flex",
          flexDirection: "column",
          gap: 2.25,
          pt: "20px !important",
          pb: 2.5,
        }}
      >
        {/* 1. Universal MCP URL + Live Exposure Pill */}
        <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              flexWrap: "wrap",
              gap: 1,
            }}
          >
            <Typography typography="s2" fontWeight={600} color="text.primary">
              Universal MCP Server URL
            </Typography>
            <Box
              component="span"
              data-testid="universal-mcp-exposure-pill"
              sx={{
                display: "inline-flex",
                alignItems: "center",
                gap: 0.6,
                px: 1.1,
                py: 0.35,
                borderRadius: 99,
                border: "1px solid",
                borderColor: "divider",
                bgcolor: isDark
                  ? alpha(theme.palette.common.white, 0.04)
                  : alpha(theme.palette.grey[500], 0.08),
                color: "text.primary",
                fontSize: 12,
                fontWeight: 600,
                fontVariantNumeric: "tabular-nums",
              }}
            >
              <Box
                component="span"
                sx={{
                  width: 7,
                  height: 7,
                  borderRadius: "50%",
                  bgcolor:
                    hasGatewayConfig && exposedTools === 0
                      ? "warning.main"
                      : "success.main",
                  flexShrink: 0,
                }}
              />
              <span>{exposureSummary}</span>
            </Box>
          </Box>

          {hasGatewayConfig && (
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                flexWrap: "wrap",
                gap: 1,
              }}
            >
              <Typography
                typography="s3"
                color="text.secondary"
                data-testid="universal-mcp-inventory-pill"
              >
                {inventorySummary}
              </Typography>
              {activeVirtualSlug && (
                <Button
                  size="small"
                  variant="text"
                  data-testid="universal-mcp-reset-endpoint-btn"
                  onClick={() => setSelectedVirtualSlug("")}
                >
                  Use unified /mcp instead
                </Button>
              )}
            </Box>
          )}

          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 1,
              p: 1,
              pl: 1.5,
              borderRadius: 1.25,
              border: "1px solid",
              borderColor: "divider",
              bgcolor: isDark
                ? alpha(theme.palette.common.white, 0.03)
                : alpha(theme.palette.grey[500], 0.05),
              minWidth: 0,
            }}
          >
            <Typography
              component="code"
              data-testid="universal-mcp-url"
              sx={{
                flex: 1,
                minWidth: 0,
                fontFamily: GATEWAY_MONO,
                fontSize: 13,
                color: "text.primary",
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
              }}
            >
              {mcpUrl}
            </Typography>
            <Button
              size="small"
              variant="outlined"
              data-testid="copy-universal-mcp-url-btn"
              startIcon={
                <Iconify
                  icon={
                    copiedKey === "url"
                      ? "solar:check-circle-bold"
                      : "solar:copy-linear"
                  }
                  width={15}
                />
              }
              onClick={() => copyText("url", mcpUrl)}
              sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
            >
              {copiedKey === "url" ? "Copied" : "Copy URL"}
            </Button>
          </Box>

          {hasGatewayConfig && (
            <Box
              sx={{
                display: "grid",
                gridTemplateColumns: {
                  xs: "1fr",
                  sm:
                    (resolvedEndpoint?.virtualServerOptions?.length || 0) > 0
                      ? "1fr 1fr"
                      : "1fr",
                },
                gap: 1.25,
                mt: 0.5,
              }}
            >
              <FormControl size="small" fullWidth>
                <InputLabel id="universal-mcp-key-label">
                  Gateway key (for /mcp resolution)
                </InputLabel>
                <Select
                  labelId="universal-mcp-key-label"
                  label="Gateway key (for /mcp resolution)"
                  value={selectedKeyId}
                  onChange={(event) => {
                    setSelectedKeyId(event.target.value);
                    setSelectedVirtualSlug("");
                  }}
                  inputProps={{ "data-testid": "universal-mcp-key-select" }}
                >
                  <MenuItem value="">
                    Unbound gateway key (no virtual-server binding)
                  </MenuItem>
                  {(gatewayKeys || [])
                    .filter((item) => item && item.status !== "revoked")
                    .map((item) => {
                      const keyId = item.gatewayKeyId || item.id;
                      if (!keyId) return null;
                      const label = item.name
                        ? `${item.name}${item.keyPrefix ? ` (${item.keyPrefix})` : ""}`
                        : item.keyPrefix || keyId;
                      return (
                        <MenuItem key={keyId} value={keyId}>
                          {label}
                        </MenuItem>
                      );
                    })}
                </Select>
              </FormControl>

              {(resolvedEndpoint?.virtualServerOptions?.length || 0) > 0 && (
                <FormControl size="small" fullWidth>
                  <InputLabel id="universal-mcp-vs-label">
                    Named endpoint (/mcp/v/&lt;slug&gt;)
                  </InputLabel>
                  <Select
                    labelId="universal-mcp-vs-label"
                    label="Named endpoint (/mcp/v/<slug>)"
                    value={selectedVirtualSlug}
                    onChange={(event) =>
                      setSelectedVirtualSlug(event.target.value)
                    }
                    inputProps={{
                      "data-testid": "universal-mcp-virtual-server-select",
                    }}
                  >
                    <MenuItem value="">Unified /mcp (key or org default)</MenuItem>
                    {resolvedEndpoint.virtualServerOptions.map((vs) => (
                      <MenuItem key={vs.slug} value={vs.slug}>
                        {`${vs.title} (/mcp/v/${vs.slug} · ${vs.toolCount === null ? "unknown tools" : `${vs.toolCount} ${vs.toolCount === 1 ? "tool" : "tools"}`})`}
                      </MenuItem>
                    ))}
                  </Select>
                </FormControl>
              )}
            </Box>
          )}

          {hasGatewayConfig && exposedTools === 0 && (
            <Alert
              severity="warning"
              data-testid="universal-mcp-zero-exposure-notice"
              sx={{ mt: 0.5 }}
            >
              <Typography typography="s2" fontWeight={600} sx={{ mb: 0.5 }}>
                This /mcp endpoint currently exposes 0 tools for this key.
              </Typography>
              <Typography typography="s3" color="text.secondary" sx={{ mb: 1 }}>
                Catalog connectors are not served on the default /mcp
                compatibility view unless the key is bound to a virtual server
                or an organization default virtual server is set. To keep key
                access explicit, pick a named /mcp/v/&lt;slug&gt; endpoint below
                or create a virtual server.
              </Typography>
              <Box
                sx={{
                  display: "flex",
                  flexWrap: "wrap",
                  alignItems: "center",
                  gap: 0.75,
                }}
              >
                {virtualServersEnabled &&
                  (resolvedEndpoint?.virtualServerOptions || []).map((vs) => (
                    <Button
                      key={vs.slug}
                      size="small"
                      variant="outlined"
                      color="inherit"
                      data-testid={`universal-mcp-pick-vs-${vs.slug}`}
                      onClick={() => setSelectedVirtualSlug(vs.slug)}
                    >
                      {`Use /mcp/v/${vs.slug} (${vs.toolCount === null ? "unknown tools" : `${vs.toolCount === null ? "unknown tools" : `${vs.toolCount} ${vs.toolCount === 1 ? "tool" : "tools"}`}`})`}
                    </Button>
                  ))}
                {virtualServersEnabled &&
                  typeof onCreateVirtualServer === "function" && (
                    <Button
                      size="small"
                      variant="contained"
                      data-testid="universal-mcp-create-vs-btn"
                      onClick={onCreateVirtualServer}
                    >
                      Create virtual server
                    </Button>
                  )}
              </Box>
            </Alert>
          )}
        </Box>

        {/* 2. Auth Mode Switch */}
        <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
          <Typography typography="s2" fontWeight={600} color="text.primary">
            Authentication mode
          </Typography>
          <Box
            role="radiogroup"
            aria-label="Universal MCP authentication mode"
            sx={{
              display: "grid",
              gridTemplateColumns: { xs: "1fr", sm: "1fr 1fr" },
              gap: 1.25,
            }}
          >
            {[
              ...(clientOAuthEnabled
                ? [
                    {
                      id: "oauth",
                      title: "Sign in with OAuth (Recommended)",
                      icon: "solar:shield-keyhole-linear",
                      badge: "Browser login · Zero static keys",
                      description:
                        "Paste just the MCP URL into Claude Code, Cursor, or Windsurf and sign in via browser OAuth 2.1.",
                    },
                  ]
                : []),
              {
                id: "token",
                title: "API Key / Scoped Token",
                icon: "solar:key-minimalistic-linear",
                badge: "Headless · CI & SDKs",
                description:
                  "Authenticate with a scoped Future AGI gateway key via Authorization: Bearer header.",
              },
            ].map((item) => {
              const selected = effectiveAuthMode === item.id;
              return (
                <ButtonBase
                  key={item.id}
                  type="button"
                  role="radio"
                  aria-checked={selected}
                  data-testid={`universal-mcp-auth-${item.id}`}
                  onClick={() => setAuthMode(item.id)}
                  sx={{
                    display: "flex",
                    flexDirection: "column",
                    alignItems: "flex-start",
                    textAlign: "left",
                    gap: 0.65,
                    p: 1.35,
                    borderRadius: 1.5,
                    border: "1px solid",
                    borderColor: selected ? "primary.main" : "divider",
                    bgcolor: selected
                      ? alpha(theme.palette.primary.main, isDark ? 0.14 : 0.06)
                      : "background.paper",
                    transition: "all 130ms ease",
                  }}
                >
                  <Box
                    sx={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      width: "100%",
                      gap: 1,
                    }}
                  >
                    <Box
                      sx={{
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 0.75,
                      }}
                    >
                      <Iconify
                        icon={item.icon}
                        width={16}
                        color={selected ? "primary.main" : "text.secondary"}
                      />
                      <Typography typography="s2" fontWeight={600}>
                        {item.title}
                      </Typography>
                    </Box>
                    <Box
                      sx={{
                        width: 16,
                        height: 16,
                        borderRadius: "50%",
                        border: "2px solid",
                        borderColor: selected
                          ? "primary.main"
                          : "text.disabled",
                        display: "inline-flex",
                        alignItems: "center",
                        justifyContent: "center",
                        flexShrink: 0,
                      }}
                    >
                      {selected && (
                        <Box
                          sx={{
                            width: 8,
                            height: 8,
                            borderRadius: "50%",
                            bgcolor: "primary.main",
                          }}
                        />
                      )}
                    </Box>
                  </Box>
                  <Typography
                    typography="s3"
                    color="text.secondary"
                    sx={{ lineHeight: 1.45 }}
                  >
                    {item.description}
                  </Typography>
                </ButtonBase>
              );
            })}
          </Box>
        </Box>

        {/* 4. 1-Click Copy Client Config Tabs */}
        <Box
          sx={{
            borderRadius: 1.5,
            border: "1px solid",
            borderColor: "divider",
            overflow: "hidden",
            minWidth: 0,
          }}
        >
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 1,
              px: 1.25,
              borderBottom: "1px solid",
              borderColor: "divider",
              bgcolor: isDark
                ? alpha(theme.palette.common.white, 0.02)
                : alpha(theme.palette.grey[500], 0.04),
            }}
          >
            <Tabs
              value={clientTab}
              onChange={(_, next) => setClientTab(next)}
              variant="scrollable"
              scrollButtons="auto"
              allowScrollButtonsMobile
              aria-label="MCP client configuration tabs"
            >
              {CLIENT_TABS.map((tab) => (
                <Tab
                  key={tab.id}
                  value={tab.id}
                  label={tab.label}
                  data-testid={`universal-mcp-client-${tab.id}`}
                />
              ))}
            </Tabs>

            <Button
              size="small"
              variant="text"
              data-testid="copy-universal-mcp-snippet-btn"
              startIcon={
                <Iconify
                  icon={
                    copiedKey === "snippet"
                      ? "solar:check-circle-bold"
                      : "solar:copy-linear"
                  }
                  width={15}
                />
              }
              onClick={() => copyText("snippet", snippet)}
              sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
            >
              {copiedKey === "snippet" ? "Copied" : "Copy"}
            </Button>
          </Box>

          {showOmegaClientId && (
            <Box sx={{ px: 1.75, pt: 1.5 }}>
              <TextField
                size="small"
                fullWidth
                label="OAuth client ID"
                value={omegaClientId}
                onChange={(event) => setOmegaClientId(event.target.value)}
                error={omegaClientIdInvalid}
                helperText={
                  omegaClientIdInvalid
                    ? "Client IDs cannot contain spaces, quotes, $, ` or \\."
                    : "The client ID registered with this gateway's OAuth server for Omega CLI."
                }
                inputProps={{ "data-testid": "universal-mcp-omega-client-id" }}
              />
            </Box>
          )}
          <Box
            component="pre"
            data-testid="universal-mcp-snippet"
            sx={{
              m: 0,
              p: 1.75,
              fontFamily: GATEWAY_MONO,
              fontSize: 12.5,
              lineHeight: 1.6,
              overflowX: "auto",
              bgcolor: "background.neutral",
              color: "text.primary",
            }}
          >
            <code>{snippet}</code>
          </Box>
        </Box>
      </DialogContent>
    </ClosableDialog>
  );
}

UniversalMcpModal.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  baseUrl: PropTypes.string,
  personalCount: PropTypes.number,
  workspaceCount: PropTypes.number,
  personalTools: PropTypes.number,
  workspaceTools: PropTypes.number,
  hasUnknownInventoryTools: PropTypes.bool,
  mcpConfigLoading: PropTypes.bool,
  mcpConfigError: PropTypes.bool,
  mcpConfig: PropTypes.shape({
    servers: PropTypes.object,
    virtual_servers: PropTypes.object,
  }),
  clientOAuthEnabled: PropTypes.bool,
  oauthMetadata: PropTypes.shape({
    authorization_endpoint: PropTypes.string,
    token_endpoint: PropTypes.string,
    registration_endpoint: PropTypes.string,
  }),
  oauthMetadataLoading: PropTypes.bool,
  gatewayKeys: PropTypes.arrayOf(PropTypes.object),
  connectedApps: PropTypes.arrayOf(PropTypes.object),
  virtualServersEnabled: PropTypes.bool,
  onCreateVirtualServer: PropTypes.func,
};
