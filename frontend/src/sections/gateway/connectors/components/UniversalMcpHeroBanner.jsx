import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import ButtonBase from "@mui/material/ButtonBase";
import Typography from "@mui/material/Typography";
import { alpha, useTheme } from "@mui/material/styles";

import Iconify from "src/components/iconify";

import { GatewayIcon } from "../../shell/gateway-icons";
import { GATEWAY_MONO } from "../../utils/fonts";
import { isPlaceholderGatewayUrl } from "../../mcp/connect/clientInstalls";
import {
  buildMcpEndpointUrl,
  buildUniversalClientSnippet,
} from "./universalMcpExposure";

const HERO_CLIENTS = [
  { id: "claude", label: "Claude" },
  { id: "claude-code", label: "Claude Code" },
  { id: "codex", label: "Codex" },
  { id: "chatgpt", label: "ChatGPT" },
  { id: "cursor", label: "Cursor" },
  { id: "vscode", label: "VS Code" },
  { id: "windsurf", label: "Windsurf" },
  { id: "omega-cli", label: "CLI" },
];

const FOCUS_SX = {
  outline: "2px solid",
  outlineColor: "border.focus",
  outlineOffset: 2,
};

export default function UniversalMcpHeroBanner({
  baseUrl,
  connectedCount = 0,
  totalTools = 0,
  clientOAuthEnabled = false,
  onOpenModal,
}) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  const [selectedClient, setSelectedClient] = useState("claude-code");
  const [showSnippet, setShowSnippet] = useState(false);
  const [copiedKey, setCopiedKey] = useState(null);

  const mcpUrl = useMemo(() => buildMcpEndpointUrl(baseUrl), [baseUrl]);
  const urlIsPlaceholder =
    Boolean(baseUrl?.isPlaceholder) || isPlaceholderGatewayUrl(mcpUrl);
  const authMode = clientOAuthEnabled ? "oauth" : "token";

  const snippet = useMemo(
    () =>
      buildUniversalClientSnippet({
        clientId: selectedClient,
        mcpUrl,
        authMode,
      }),
    [selectedClient, mcpUrl, authMode],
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
    <Box
      component="section"
      aria-label="Universal MCP endpoint"
      data-testid="universal-mcp-hero-banner"
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 1.25,
        p: 1.75,
        borderRadius: 1.5,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: isDark
          ? alpha(theme.palette.primary.main, 0.06)
          : alpha(theme.palette.primary.main, 0.03),
        minWidth: 0,
      }}
    >
      {/* Top row: Universal MCP Endpoint + URL + Copy + Setup */}
      <Box
        sx={{
          display: "flex",
          alignItems: { xs: "flex-start", md: "center" },
          justifyContent: "space-between",
          flexDirection: { xs: "column", md: "row" },
          gap: 1.25,
          minWidth: 0,
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1.25,
            minWidth: 0,
          }}
        >
          <Box
            sx={{
              width: 32,
              height: 32,
              borderRadius: 1,
              display: "inline-flex",
              alignItems: "center",
              justifyContent: "center",
              flexShrink: 0,
              bgcolor: alpha(
                theme.palette.primary.main,
                isDark ? 0.18 : 0.1,
              ),
              color: "primary.main",
            }}
          >
            <GatewayIcon name="mcp" size={16} aria-hidden />
          </Box>
          <Box sx={{ minWidth: 0 }}>
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                flexWrap: "wrap",
                gap: 0.75,
              }}
            >
              <Typography
                component="h2"
                typography="s1"
                fontWeight="fontWeightMedium"
                color="text.primary"
              >
                Universal MCP Hub
              </Typography>
              <Box
                component="span"
                sx={{
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 0.5,
                  px: 0.85,
                  py: 0.15,
                  borderRadius: "9999px",
                  border: "1px solid",
                  borderColor: "divider",
                  bgcolor: "background.paper",
                  color: "text.secondary",
                  typography: "s3",
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                <Box
                  component="span"
                  sx={{
                    width: 6,
                    height: 6,
                    borderRadius: "50%",
                    bgcolor:
                      connectedCount > 0 ? "success.main" : "text.disabled",
                    flexShrink: 0,
                  }}
                />
                <span>
                  {connectedCount > 0
                    ? `${connectedCount} connected${totalTools > 0 ? ` · ${totalTools.toLocaleString()} tools` : ""}`
                    : "Org hub (/mcp) · Per-app endpoints at /mcp/v/<app>"}
                </span>
              </Box>
            </Box>
            <Typography typography="s3" color="text.secondary">
              Org hub URL for your default or key-bound virtual server. Open any
              connected app below for its dedicated{" "}
              <Box
                component="code"
                sx={{ fontFamily: GATEWAY_MONO, fontSize: "inherit" }}
              >
                /mcp/v/&lt;slug&gt;
              </Box>{" "}
              endpoint.
            </Typography>
          </Box>
        </Box>

        {/* Endpoint URL copy strip */}
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 0.75,
            p: 0.5,
            pl: 1.25,
            borderRadius: 1.25,
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
            width: { xs: "100%", md: "auto" },
            maxWidth: "100%",
            minWidth: 0,
          }}
        >
          <Typography
            typography="s3"
            color="text.secondary"
            fontWeight="fontWeightMedium"
            sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
          >
            Org hub
          </Typography>
          <Typography
            component="code"
            data-testid="hero-mcp-endpoint-url"
            sx={{
              fontFamily: GATEWAY_MONO,
              fontSize: 12,
              color: "text.primary",
              overflow: "hidden",
              textOverflow: "ellipsis",
              whiteSpace: "nowrap",
              maxWidth: { xs: "100%", md: 280, lg: 340 },
              flex: 1,
              minWidth: 0,
            }}
          >
            {mcpUrl}
          </Typography>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={urlIsPlaceholder}
            data-testid="hero-copy-mcp-url-btn"
            startIcon={
              <Iconify
                icon={
                  copiedKey === "url"
                    ? "solar:check-circle-bold"
                    : "solar:copy-linear"
                }
                width={13}
              />
            }
            onClick={() => copyText("url", mcpUrl)}
            sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
          >
            {copiedKey === "url" ? "Copied" : "Copy URL"}
          </Button>
          {typeof onOpenModal === "function" && (
            <Button
              size="small"
              variant="outlined"
              color="primary"
              data-testid="hero-open-mcp-modal-btn"
              onClick={onOpenModal}
              sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
            >
              Configure
            </Button>
          )}
        </Box>
      </Box>

      {/* Bottom row: 1-click install client tabs */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          flexWrap: "wrap",
          gap: 0.75,
          minWidth: 0,
        }}
      >
        <Box
          role="group"
          aria-label="Install in AI client"
          data-testid="hero-mcp-client-tabs"
          sx={{
            display: "flex",
            alignItems: "center",
            flexWrap: "wrap",
            gap: 0.625,
            minWidth: 0,
          }}
        >
          <Typography
            typography="s3"
            color="text.secondary"
            fontWeight="fontWeightMedium"
            sx={{ mr: 0.25 }}
          >
            1-click install:
          </Typography>
          {HERO_CLIENTS.map((client) => {
            const active = showSnippet && selectedClient === client.id;
            return (
              <ButtonBase
                key={client.id}
                type="button"
                aria-pressed={active}
                data-testid={`hero-client-tab-${client.id}`}
                onClick={() => {
                  if (showSnippet && selectedClient === client.id) {
                    setShowSnippet(false);
                  } else {
                    setSelectedClient(client.id);
                    setShowSnippet(true);
                  }
                }}
                sx={{
                  display: "inline-flex",
                  alignItems: "center",
                  px: 1.1,
                  py: 0.35,
                  borderRadius: "9999px",
                  border: "1px solid",
                  borderColor: active ? "primary.main" : "divider",
                  bgcolor: active
                    ? alpha(theme.palette.primary.main, isDark ? 0.16 : 0.08)
                    : "background.paper",
                  color: active ? "primary.main" : "text.secondary",
                  typography: "s3",
                  fontWeight: active ? 600 : 500,
                  whiteSpace: "nowrap",
                  transition: "all 130ms ease",
                  "&:hover": {
                    borderColor: "border.strong",
                    color: "text.primary",
                  },
                  "&:focus-visible": FOCUS_SX,
                }}
              >
                {client.label}
              </ButtonBase>
            );
          })}
        </Box>
      </Box>

      {/* Expandable 1-click install command preview */}
      {showSnippet && (
        <Box
          data-testid="hero-mcp-snippet-box"
          sx={{
            display: "flex",
            alignItems: "flex-start",
            justifyContent: "space-between",
            gap: 1.25,
            p: 1.25,
            borderRadius: 1.25,
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
            minWidth: 0,
          }}
        >
          <Box
            component="pre"
            data-testid="hero-mcp-snippet"
            sx={{
              m: 0,
              flex: 1,
              minWidth: 0,
              fontFamily: GATEWAY_MONO,
              fontSize: 11,
              lineHeight: 1.55,
              color: "text.primary",
              overflowX: "auto",
            }}
          >
            <Box component="code" sx={{ fontFamily: GATEWAY_MONO }}>
              {snippet}
            </Box>
          </Box>
          <Button
            size="small"
            variant="outlined"
            disabled={urlIsPlaceholder}
            data-testid="hero-copy-snippet-btn"
            startIcon={
              <Iconify
                icon={
                  copiedKey === "snippet"
                    ? "solar:check-circle-bold"
                    : "solar:copy-linear"
                }
                width={13}
              />
            }
            onClick={() => copyText("snippet", snippet)}
            sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
          >
            {copiedKey === "snippet" ? "Copied" : "Copy"}
          </Button>
        </Box>
      )}
    </Box>
  );
}

UniversalMcpHeroBanner.propTypes = {
  baseUrl: PropTypes.oneOfType([
    PropTypes.string,
    PropTypes.shape({ url: PropTypes.string, isPlaceholder: PropTypes.bool }),
  ]),
  connectedCount: PropTypes.number,
  totalTools: PropTypes.number,
  clientOAuthEnabled: PropTypes.bool,
  onOpenModal: PropTypes.func,
};
