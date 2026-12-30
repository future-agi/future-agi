import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import ButtonBase from "@mui/material/ButtonBase";
import Typography from "@mui/material/Typography";
import { alpha } from "@mui/material/styles";

import { GatewayIcon } from "../../shell/gateway-icons";
import { mcpEndpoint } from "../../mcp/virtual/virtualServers";
import { GATEWAY_MONO } from "../../utils/fonts";
import { PLACEHOLDER_BASE_URL, trimBaseUrl } from "../../utils/snippetBaseUrl";

// Copy-ready ways to reach an app's tools through the gateway, in the app's
// drawer: the gateway's MCP endpoint for an MCP client (Virtual MCP), and
// the gateway's tool catalog API (GET /v1/tools?connector=<id>) from Python
// or TypeScript. Copying never sends a request. The key is the gateway API
// key the Overview quickstart uses (AGENTCC_API_KEY).
// eslint-disable-next-line react-refresh/only-export-components
export const API_KEY_ENV = "AGENTCC_API_KEY";

const TABS = [
  { id: "mcp", label: "Virtual MCP" },
  { id: "python", label: "Python" },
  { id: "typescript", label: "TypeScript" },
];

const FOCUS = {
  outline: "2px solid",
  outlineColor: "border.focus",
  outlineOffset: 2,
};

// The gateway's per-app MCP endpoint: its origin (the base URL without /v1)
// + /mcp/v/<slug> (or /mcp when no slug is supplied). An app's own virtual
// server is served there whatever the organization lets its keys use at /mcp.
// Plain /mcp never serves catalog connectors without a bound virtual server.
// eslint-disable-next-line react-refresh/only-export-components
export function gatewayMcpUrl(baseUrl, slug) {
  const base = trimBaseUrl(baseUrl) || PLACEHOLDER_BASE_URL;
  const cleanSlug = typeof slug === "string" ? slug.trim() : "";
  return mcpEndpoint(base, encodeURIComponent(cleanSlug));
}

// The slug is the app's id when left out: adding an app names its virtual
// server after it. A null slug (no virtual server of its own) gives /mcp.
// eslint-disable-next-line react-refresh/only-export-components
export function connectorSnippets(appId, baseUrl, slug = appId) {
  const base = trimBaseUrl(baseUrl) || PLACEHOLDER_BASE_URL;
  const mcpUrl = gatewayMcpUrl(base, slug);
  const toolsUrl = `${base}/tools`;
  const id = JSON.stringify(appId);
  const serverKey = slug || "futureagi-gateway";
  return {
    mcp: JSON.stringify(
      {
        mcpServers: {
          [serverKey]: {
            url: mcpUrl,
            headers: { Authorization: `Bearer \${${API_KEY_ENV}}` },
          },
        },
      },
      null,
      2,
    ),
    python: [
      "# Install: python -m pip install requests",
      "import os",
      "import requests",
      "",
      "response = requests.get(",
      `    ${JSON.stringify(toolsUrl)},`,
      `    params={"connector": ${id}},`,
      `    headers={"Authorization": f"Bearer {os.environ['${API_KEY_ENV}']}"},`,
      ")",
      'for tool in response.json()["data"]:',
      '    print(tool["full_name"])',
    ].join("\n"),
    typescript: [
      `const url = new URL(${JSON.stringify(toolsUrl)});`,
      `url.searchParams.set("connector", ${id});`,
      "",
      "const response = await fetch(url, {",
      `  headers: { Authorization: \`Bearer \${process.env.${API_KEY_ENV}}\` },`,
      "});",
      "const { data } = await response.json();",
      "console.log(data.map((tool) => tool.full_name));",
    ].join("\n"),
  };
}

function CopyAction({ text, label, testId }) {
  const [copied, setCopied] = useState(false);
  const timer = useRef(null);
  useEffect(() => () => window.clearTimeout(timer.current), []);
  useEffect(() => setCopied(false), [text]);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      window.clearTimeout(timer.current);
      timer.current = window.setTimeout(() => setCopied(false), 1800);
    } catch {
      setCopied(false);
    }
  };
  return (
    <ButtonBase
      type="button"
      onClick={copy}
      aria-label={label}
      data-testid={testId}
      sx={(theme) => ({
        display: "inline-flex",
        alignItems: "center",
        gap: 0.5,
        flexShrink: 0,
        height: 26,
        px: 1,
        borderRadius: 0.75,
        border: "1px solid",
        borderColor: copied ? "success.main" : "divider",
        bgcolor: copied
          ? alpha(theme.palette.success.main, 0.1)
          : "background.paper",
        color: copied ? "success.main" : "text.primary",
        typography: "s3",
        fontWeight: 500,
        transition: "border-color 140ms ease, color 140ms ease",
        "&:hover": { borderColor: copied ? "success.main" : "border.strong" },
        "&:focus-visible": FOCUS,
      })}
    >
      <GatewayIcon name="copy" size={13} aria-hidden />
      <span aria-live="polite">{copied ? "Copied" : "Copy"}</span>
    </ButtonBase>
  );
}

CopyAction.propTypes = {
  text: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  testId: PropTypes.string,
};

export default function ConnectorSnippetPanel({
  appId,
  appName,
  baseUrl,
  slug,
  virtualServer = appId,
  placeholder = true,
}) {
  const [tab, setTab] = useState("mcp");
  const effectiveSlug = slug || virtualServer;
  const snippets = useMemo(
    () => connectorSnippets(appId, baseUrl, effectiveSlug),
    [appId, baseUrl, effectiveSlug],
  );
  const mcpUrl = gatewayMcpUrl(baseUrl, effectiveSlug);
  const name = appName || appId;

  return (
    <Box
      component="section"
      aria-label="Use from code"
      data-testid="connector-mcp-snippets"
      sx={{ display: "flex", flexDirection: "column", gap: 1, minWidth: 0 }}
    >
      <Typography component="h3" typography="s1" fontWeight="fontWeightMedium">
        Use from code
      </Typography>

      {/* One-click Virtual MCP URL */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 1,
          minWidth: 0,
          pl: 1.25,
          pr: 0.5,
          py: 0.5,
          borderRadius: 1.25,
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.default",
        }}
      >
        <Typography
          typography="s3"
          color="text.secondary"
          fontWeight={500}
          sx={{ flexShrink: 0 }}
        >
          Virtual MCP URL
        </Typography>
        <Box
          component="code"
          data-testid="connector-mcp-url"
          sx={{
            flex: 1,
            minWidth: 0,
            fontFamily: GATEWAY_MONO,
            typography: "s3",
            color: "text.primary",
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
        >
          {mcpUrl}
        </Box>
        <CopyAction
          text={mcpUrl}
          label="Copy Virtual MCP URL"
          testId="copy-connector-mcp-url"
        />
      </Box>

      <Box
        sx={{
          borderRadius: 1.25,
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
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
            px: 1,
            py: 0.75,
            borderBottom: "1px solid",
            borderColor: "divider",
            bgcolor: "background.default",
          }}
        >
          <Box
            role="tablist"
            aria-label="Snippet format"
            sx={{ display: "inline-flex", alignItems: "center", gap: 0.5 }}
          >
            {TABS.map((item) => {
              const active = tab === item.id;
              return (
                <ButtonBase
                  key={item.id}
                  role="tab"
                  type="button"
                  aria-selected={active}
                  onClick={() => setTab(item.id)}
                  sx={(theme) => ({
                    height: 26,
                    px: 1,
                    borderRadius: 0.75,
                    typography: "s3",
                    fontWeight: active ? 500 : 400,
                    color: active ? "text.primary" : "text.secondary",
                    bgcolor: active ? "background.paper" : "transparent",
                    border: "1px solid",
                    borderColor: active ? "divider" : "transparent",
                    "&:hover": {
                      color: "text.primary",
                      bgcolor: active
                        ? "background.paper"
                        : alpha(theme.palette.text.primary, 0.05),
                    },
                    "&:focus-visible": FOCUS,
                  })}
                >
                  {item.label}
                </ButtonBase>
              );
            })}
          </Box>
          <CopyAction
            text={snippets[tab]}
            label={`Copy ${TABS.find((item) => item.id === tab).label} snippet`}
            testId="copy-connector-snippet"
          />
        </Box>
        <Box
          component="pre"
          role="tabpanel"
          aria-label={`${TABS.find((item) => item.id === tab).label} snippet`}
          sx={{
            m: 0,
            p: 1.5,
            overflowX: "auto",
            fontFamily: GATEWAY_MONO,
            typography: "s3",
            color: "text.primary",
            lineHeight: 1.6,
          }}
        >
          <Box component="code" sx={{ fontFamily: GATEWAY_MONO }}>
            {snippets[tab]}
          </Box>
        </Box>
      </Box>

      <Typography typography="s3" color="text.secondary">
        {tab === "mcp"
          ? `${name}'s tools are served at this endpoint once it is connected.`
          : `Lists ${name}'s tools from the gateway's catalog.`}{" "}
        Set {API_KEY_ENV} to a gateway API key.
        {placeholder &&
          " Replace YOUR_GATEWAY_URL with your gateway's address."}
      </Typography>
    </Box>
  );
}

ConnectorSnippetPanel.propTypes = {
  appId: PropTypes.string.isRequired,
  appName: PropTypes.string,
  baseUrl: PropTypes.string,
  // The slug of the virtual server to show, before virtualServer.
  slug: PropTypes.string,
  // The slug of the app's own virtual server, the app's id when left out;
  // null for an app without one, which shows /mcp.
  virtualServer: PropTypes.string,
  // The URL is the placeholder, not the gateway's confirmed address.
  placeholder: PropTypes.bool,
};
