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

export function buildUniversalMcpUrl(
  baseUrl,
  _visibility,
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

export function buildUniversalClientSnippet({
  clientId,
  mcpUrl,
  authMode = "token",
  visibility,
}) {
  const isOAuth = authMode === "oauth";
  const serverName =
    visibility === "workspace" ? "future-agi-workspace" : "future-agi-mcp";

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
    return isOAuth
      ? `# Authenticate via browser OAuth & mount connected tools
omega mcp login --url "${mcpUrl}"
omega chat --mcp ${serverName}`
      : `# Use a scoped gateway API key with Omega CLI
export ${API_KEY_ENV}="sk-agentcc-..."
omega mcp connect --url "${mcpUrl}" --auth bearer`;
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
  mcpConfig = null,
  gatewayKeys = [],
  connectedApps = [],
  virtualServersEnabled = true,
  onCreateVirtualServer = null,
}) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  const [authMode, setAuthMode] = useState("token");
  const [visibility, setVisibility] = useState("all");
  const [clientTab, setClientTab] = useState("claude-code");
  const [selectedKeyId, setSelectedKeyId] = useState("");
  const [selectedVirtualSlug, setSelectedVirtualSlug] = useState("");
  const [copiedKey, setCopiedKey] = useState(null);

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
    () => buildUniversalMcpUrl(baseUrl, visibility, activeVirtualSlug),
    [baseUrl, visibility, activeVirtualSlug],
  );

  const inventoryTools =
    visibility === "workspace"
      ? workspaceTools
      : personalTools + workspaceTools;

  const inventorySummary = useMemo(() => {
    const toolsText = `${inventoryTools.toLocaleString()} ${inventoryTools === 1 ? "tool" : "tools"}`;
    if (visibility === "workspace") {
      return `Connected inventory: ${workspaceCount} Workspace ${workspaceCount === 1 ? "app" : "apps"} · ${toolsText}`;
    }
    return `Connected inventory: ${personalCount} Personal + ${workspaceCount} Workspace apps · ${toolsText}`;
  }, [visibility, personalCount, workspaceCount, inventoryTools]);

  const exposedTools = hasGatewayConfig
    ? resolvedEndpoint?.effectiveTools ?? 0
    : inventoryTools;

  const exposureSummary = useMemo(() => {
    const toolsText = `${exposedTools.toLocaleString()} ${exposedTools === 1 ? "tool" : "tools"}`;
    if (!hasGatewayConfig) {
      if (visibility === "workspace") {
        return `Exposes ${workspaceCount} Workspace ${workspaceCount === 1 ? "app" : "apps"} · ${toolsText}`;
      }
      return `Exposes ${personalCount} Personal + ${workspaceCount} Workspace apps · ${toolsText}`;
    }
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
    resolvedEndpoint,
    visibility,
    personalCount,
    workspaceCount,
    exposedTools,
  ]);

  const snippet = useMemo(
    () =>
      buildUniversalClientSnippet({
        clientId: clientTab,
        mcpUrl,
        authMode,
        visibility,
      }),
    [clientTab, mcpUrl, authMode, visibility],
  );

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
                  sx={{ py: 0, minHeight: 24 }}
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
                        {`${vs.title} (/mcp/v/${vs.slug} · ${vs.toolCount} ${vs.toolCount === 1 ? "tool" : "tools"})`}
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
                      {`Use /mcp/v/${vs.slug} (${vs.toolCount} ${vs.toolCount === 1 ? "tool" : "tools"})`}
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
              {
                id: "oauth",
                title: "Sign in with OAuth (Recommended)",
                icon: "solar:shield-keyhole-linear",
                badge: "Browser login · Zero static keys",
                description:
                  "Paste just the MCP URL into Claude Code, Cursor, or Windsurf and sign in via browser OAuth 2.1.",
              },
              {
                id: "token",
                title: "API Key / Scoped Token",
                icon: "solar:key-minimalistic-linear",
                badge: "Headless · CI & SDKs",
                description:
                  "Authenticate with a scoped Future AGI gateway key via Authorization: Bearer header.",
              },
            ].map((item) => {
              const selected = authMode === item.id;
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

        {/* 3. Connection Visibility Scope Toggle */}
        <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
          <Typography typography="s2" fontWeight={600} color="text.primary">
            Connection visibility scope
          </Typography>
          <Box
            role="radiogroup"
            aria-label="Universal MCP connection visibility"
            sx={{
              display: "inline-flex",
              flexWrap: "wrap",
              gap: 0.75,
              p: 0.5,
              borderRadius: 1.25,
              border: "1px solid",
              borderColor: "divider",
              bgcolor: isDark
                ? alpha(theme.palette.common.white, 0.025)
                : alpha(theme.palette.grey[500], 0.055),
              alignSelf: "flex-start",
              maxWidth: "100%",
            }}
          >
            {[
              {
                id: "all",
                label: `My Personal + Workspace apps (${personalCount + workspaceCount})`,
              },
              {
                id: "workspace",
                label: `Workspace apps only (${workspaceCount})`,
              },
            ].map((opt) => {
              const active = visibility === opt.id;
              return (
                <ButtonBase
                  key={opt.id}
                  type="button"
                  role="radio"
                  aria-checked={active}
                  data-testid={`universal-mcp-scope-${opt.id}`}
                  onClick={() => setVisibility(opt.id)}
                  sx={{
                    px: 1.4,
                    py: 0.65,
                    borderRadius: 1,
                    fontSize: 12.5,
                    fontWeight: active ? 600 : 500,
                    fontVariantNumeric: "tabular-nums",
                    color: active ? "text.primary" : "text.secondary",
                    bgcolor: active ? "background.paper" : "transparent",
                    boxShadow: active
                      ? isDark
                        ? "0 1px 3px rgba(0,0,0,0.45)"
                        : "0 1px 3px rgba(15,23,42,0.08)"
                      : "none",
                  }}
                >
                  {opt.label}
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
  mcpConfig: PropTypes.shape({
    servers: PropTypes.object,
    virtual_servers: PropTypes.object,
  }),
  gatewayKeys: PropTypes.arrayOf(PropTypes.object),
  connectedApps: PropTypes.arrayOf(PropTypes.object),
  virtualServersEnabled: PropTypes.bool,
  onCreateVirtualServer: PropTypes.func,
};
