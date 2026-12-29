import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import ButtonBase from "@mui/material/ButtonBase";
import Link from "@mui/material/Link";
import Typography from "@mui/material/Typography";
import { alpha, useTheme } from "@mui/material/styles";

import Iconify from "src/components/iconify";

import {
  clientInstalls,
  isPlaceholderGatewayUrl,
} from "../../mcp/connect/clientInstalls";
import { SLUG_PATTERN } from "../../mcp/virtual/virtualServers";
import { GATEWAY_MONO } from "../../utils/fonts";
import { resolvePerAppEndpointUrl } from "./ManagedMcpEndpointCard";

const INSTALL_TABS = [
  { id: "claude", label: "Claude", sourceId: "claude" },
  { id: "claude-code", label: "Claude Code", sourceId: "claude-code" },
  { id: "codex", label: "Codex", sourceId: "codex" },
  { id: "chatgpt", label: "ChatGPT", sourceId: "chatgpt" },
  { id: "cursor", label: "Cursor", sourceId: "cursor" },
  { id: "vscode", label: "VS Code", sourceId: "vscode" },
  { id: "windsurf", label: "Windsurf", sourceId: "windsurf" },
  { id: "json-cli", label: "JSON/CLI", sourceId: "omega" },
];

const FALLBACK_ORIGIN = "https://gateway.invalid";

const FOCUS_SX = {
  outline: "2px solid",
  outlineColor: "border.focus",
  outlineOffset: 2,
};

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

export default function ManagedMcpInstallTabs({
  appName,
  appId,
  endpoint,
  baseUrl,
}) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  const [selectedTab, setSelectedTab] = useState("claude-code");
  const [copied, setCopied] = useState(false);
  const timerRef = useRef(null);

  const slug = endpoint?.slug || appId;
  const endpointUrl = resolvePerAppEndpointUrl({ endpoint, baseUrl, appId });
  const clientOAuthEnabled = endpoint?.client_oauth_enabled !== false;

  const installMap = useMemo(
    () =>
      buildManagedClientInstallMap({
        endpointUrl,
        baseUrl,
        slug,
        clientOAuthEnabled,
      }),
    [endpointUrl, baseUrl, slug, clientOAuthEnabled],
  );

  const activeTabDef =
    INSTALL_TABS.find((t) => t.id === selectedTab) || INSTALL_TABS[0];
  const activeInstall =
    installMap.get(activeTabDef.id) || installMap.get(activeTabDef.sourceId);

  useEffect(() => () => window.clearTimeout(timerRef.current), []);
  useEffect(() => setCopied(false), [selectedTab, endpointUrl]);

  const handleCopy = async () => {
    if (!activeInstall?.snippet) return;
    try {
      if (navigator?.clipboard?.writeText) {
        await navigator.clipboard.writeText(activeInstall.snippet);
      }
      setCopied(true);
      window.clearTimeout(timerRef.current);
      timerRef.current = window.setTimeout(() => setCopied(false), 1800);
    } catch {
      setCopied(false);
    }
  };

  return (
    <Box
      component="section"
      aria-label={`Connect ${appName} MCP in your AI client`}
      data-testid="managed-mcp-install-tabs"
      sx={{
        p: 2,
        borderRadius: 1.5,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
        minWidth: 0,
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          flexWrap: "wrap",
          gap: 1,
        }}
      >
        <Box>
          <Typography
            component="h2"
            typography="s1"
            fontWeight="fontWeightSemiBold"
            color="text.primary"
          >
            Connect from an AI client
          </Typography>
          <Typography typography="s3" color="text.secondary">
            1-click setup snippets targeting your dedicated {appName} MCP
            endpoint.
          </Typography>
        </Box>
      </Box>

      {/* 8 Client Selector Pills */}
      <Box
        role="tablist"
        aria-label="MCP client setup tabs"
        sx={{
          display: "flex",
          alignItems: "center",
          flexWrap: "wrap",
          gap: 0.75,
        }}
      >
        {INSTALL_TABS.map((tab) => {
          const active = tab.id === selectedTab;
          return (
            <ButtonBase
              key={tab.id}
              type="button"
              role="tab"
              aria-selected={active}
              data-testid={`managed-install-tab-${tab.id}`}
              onClick={() => setSelectedTab(tab.id)}
              sx={{
                display: "inline-flex",
                alignItems: "center",
                px: 1.25,
                py: 0.5,
                borderRadius: "9999px",
                border: "1px solid",
                borderColor: active ? "primary.main" : "divider",
                bgcolor: active
                  ? alpha(theme.palette.primary.main, isDark ? 0.18 : 0.08)
                  : "background.default",
                color: active ? "primary.main" : "text.secondary",
                typography: "s3",
                fontWeight: active ? 600 : 500,
                whiteSpace: "nowrap",
                transition: "all 130ms ease",
                "&:hover": {
                  borderColor: active ? "primary.main" : "border.strong",
                  color: active ? "primary.main" : "text.primary",
                },
                "&:focus-visible": FOCUS_SX,
              }}
            >
              {tab.label}
            </ButtonBase>
          );
        })}
      </Box>

      {/* Active client snippet panel */}
      {activeInstall?.oauthUnavailable ? (
        <Alert severity="info" data-testid="managed-install-oauth-off-alert">
          {activeInstall.note}
        </Alert>
      ) : (
        <Box
          role="tabpanel"
          aria-label={`${activeTabDef.label} install snippet`}
          sx={{
            borderRadius: 1.25,
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.default",
            overflow: "hidden",
            minWidth: 0,
          }}
        >
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              flexWrap: "wrap",
              gap: 1,
              px: 1.5,
              py: 1,
              borderBottom: "1px solid",
              borderColor: "divider",
              bgcolor: "background.paper",
            }}
          >
            <Typography
              typography="s3"
              fontWeight="fontWeightMedium"
              color="text.primary"
            >
              {activeInstall?.name || activeTabDef.label}
            </Typography>
            <Box sx={{ display: "inline-flex", alignItems: "center", gap: 1 }}>
              {activeInstall?.deepLink && (
                <Button
                  size="small"
                  variant="outlined"
                  color="primary"
                  component="a"
                  href={activeInstall.deepLink}
                  data-testid={`managed-install-deeplink-${activeTabDef.id}`}
                  startIcon={
                    <Iconify icon="solar:arrow-right-up-linear" width={13} />
                  }
                >
                  {`Install in ${activeTabDef.label}`}
                </Button>
              )}
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                disabled={activeInstall?.isPlaceholder || !activeInstall?.snippet}
                data-testid="managed-install-copy-btn"
                startIcon={
                  <Iconify
                    icon={
                      copied ? "solar:check-circle-bold" : "solar:copy-linear"
                    }
                    width={13}
                  />
                }
                onClick={handleCopy}
              >
                {copied ? "Copied" : "Copy"}
              </Button>
            </Box>
          </Box>

          <Box
            component="pre"
            data-testid="managed-install-snippet"
            sx={{
              m: 0,
              p: 1.5,
              overflowX: "auto",
              fontFamily: GATEWAY_MONO,
              typography: "s3",
              lineHeight: 1.6,
              color: "text.primary",
            }}
          >
            <Box component="code" sx={{ fontFamily: GATEWAY_MONO }}>
              {activeInstall?.snippet || endpointUrl}
            </Box>
          </Box>
        </Box>
      )}

      {/* Client instructions note & docs link */}
      {activeInstall?.note && !activeInstall?.oauthUnavailable && (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            flexWrap: "wrap",
            gap: 1,
          }}
        >
          <Typography typography="s3" color="text.secondary">
            {activeInstall.note}
          </Typography>
          {activeInstall.docs && (
            <Link
              href={activeInstall.docs}
              target="_blank"
              rel="noopener noreferrer"
              typography="s3"
              color="text.link"
              sx={{
                display: "inline-flex",
                alignItems: "center",
                gap: 0.4,
                flexShrink: 0,
              }}
            >
              <span>Client docs</span>
              <Iconify icon="solar:arrow-right-up-linear" width={12} />
            </Link>
          )}
        </Box>
      )}
    </Box>
  );
}

ManagedMcpInstallTabs.propTypes = {
  appName: PropTypes.string.isRequired,
  appId: PropTypes.string.isRequired,
  endpoint: PropTypes.shape({
    url: PropTypes.string,
    slug: PropTypes.string,
    client_oauth_enabled: PropTypes.bool,
  }),
  baseUrl: PropTypes.string,
};
