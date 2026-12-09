import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import ButtonBase from "@mui/material/ButtonBase";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import Tab from "@mui/material/Tab";
import Tabs from "@mui/material/Tabs";
import Typography from "@mui/material/Typography";
import { alpha, useTheme } from "@mui/material/styles";

import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";

import { GATEWAY_MONO } from "../../utils/fonts";

const CLIENT_TABS = [
  { id: "claude-code", label: "Claude Code" },
  { id: "cursor", label: "Cursor" },
  { id: "windsurf", label: "Windsurf" },
  { id: "vscode", label: "VS Code" },
  { id: "omega-cli", label: "Omega CLI" },
  { id: "sdk", label: "Python / TS SDK" },
];

export function buildUniversalMcpUrl(baseUrl, visibility) {
  const raw =
    typeof baseUrl === "string"
      ? baseUrl
      : typeof baseUrl?.url === "string"
        ? baseUrl.url
        : "";
  const clean = (raw.trim() || "https://gateway.futureagi.com").replace(
    /\/+$/,
    "",
  );
  const suffix = visibility === "workspace" ? "?scope=workspace" : "?scope=all";
  return `${clean}/mcp/universal${suffix}`;
}

export function buildUniversalClientSnippet({
  clientId,
  mcpUrl,
  authMode,
  visibility,
}) {
  const isOAuth = authMode === "oauth";
  const serverName =
    visibility === "workspace" ? "future-agi-workspace" : "future-agi-mcp";

  if (clientId === "claude-code") {
    if (isOAuth) {
      return `# One-command OAuth login (browser sign-in opens automatically)
claude mcp add --transport http ${serverName} "${mcpUrl}"`;
    }
    return `# Scoped API Key mode (headless / CI)
claude mcp add --transport http ${serverName} "${mcpUrl}" \\
  --header "Authorization: Bearer \${FUTURE_AGI_API_KEY}"`;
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
                Authorization: "Bearer ${env:FUTURE_AGI_API_KEY}",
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
                Authorization: "Bearer ${env:FUTURE_AGI_API_KEY}",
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
                Authorization: "Bearer ${input:futureAgiApiKey}",
              },
            },
      },
    };
    return `// .vscode/mcp.json\n${JSON.stringify(config, null, 2)}`;
  }

  if (clientId === "omega-cli") {
    return isOAuth
      ? `# Authenticate once via browser OAuth & mount all connected tools
omega mcp login --url "${mcpUrl}"
omega chat --mcp ${serverName}`
      : `# Use scoped gateway token with Omega CLI
export FUTURE_AGI_API_KEY="fagi_sk_..."
omega mcp connect --url "${mcpUrl}" --auth bearer`;
  }

  // Python / TS SDK
  if (isOAuth) {
    return `# Python (Future AGI Agent SDK)
from futureagi.mcp import UniversalMCPClient

client = UniversalMCPClient(
    url="${mcpUrl}",
    auth="oauth",  # opens interactive OAuth 2.1 browser login
)
tools = await client.list_tools()  # Zero-LLM dynamic routing (-99.96% tokens)

// TypeScript
import { createUniversalMcpClient } from "@future-agi/gateway-sdk";
const mcp = createUniversalMcpClient({ url: "${mcpUrl}", auth: "oauth" });`;
  }

  return `# Python (Future AGI Agent SDK)
import os
from futureagi.mcp import UniversalMCPClient

client = UniversalMCPClient(
    url="${mcpUrl}",
    api_key=os.environ["FUTURE_AGI_API_KEY"],
)
tools = await client.list_tools()

// TypeScript
import { createUniversalMcpClient } from "@future-agi/gateway-sdk";
const mcp = createUniversalMcpClient({
  url: "${mcpUrl}",
  apiKey: process.env.FUTURE_AGI_API_KEY,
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
}) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  const [authMode, setAuthMode] = useState("oauth");
  const [visibility, setVisibility] = useState("all");
  const [clientTab, setClientTab] = useState("claude-code");
  const [copiedKey, setCopiedKey] = useState(null);

  const mcpUrl = useMemo(
    () => buildUniversalMcpUrl(baseUrl, visibility),
    [baseUrl, visibility],
  );

  const exposedTools =
    visibility === "workspace"
      ? workspaceTools
      : personalTools + workspaceTools;

  const exposureSummary = useMemo(() => {
    const toolsText = `${exposedTools.toLocaleString()} ${exposedTools === 1 ? "tool" : "tools"}`;
    if (visibility === "workspace") {
      return `Exposes ${workspaceCount} Workspace ${workspaceCount === 1 ? "app" : "apps"} · ${toolsText}`;
    }
    return `Exposes ${personalCount} Personal + ${workspaceCount} Workspace apps · ${toolsText}`;
  }, [visibility, personalCount, workspaceCount, exposedTools]);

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
                fontSize: 11,
                fontWeight: 600,
                border: "1px solid",
                borderColor: alpha(theme.palette.primary.main, 0.35),
                bgcolor: alpha(
                  theme.palette.primary.main,
                  isDark ? 0.16 : 0.08,
                ),
                color: isDark ? "primary.light" : "primary.dark",
              }}
            >
              Streamable HTTP 2025-11-25
            </Box>
            <Box
              component="span"
              sx={{
                px: 0.9,
                py: 0.2,
                borderRadius: 99,
                fontSize: 11,
                fontWeight: 600,
                fontVariantNumeric: "tabular-nums",
                border: "1px solid",
                borderColor: alpha(theme.palette.success.main, 0.35),
                bgcolor: alpha(
                  theme.palette.success.main,
                  isDark ? 0.14 : 0.08,
                ),
                color: isDark ? "success.light" : "success.dark",
              }}
            >
              Zero-LLM routing · -99.96% context overhead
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
                  bgcolor: "success.main",
                  flexShrink: 0,
                }}
              />
              <span>{exposureSummary}</span>
            </Box>
          </Box>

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
};
