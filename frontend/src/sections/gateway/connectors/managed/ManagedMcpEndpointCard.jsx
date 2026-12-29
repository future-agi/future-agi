import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";
import { alpha, useTheme } from "@mui/material/styles";

import Iconify from "src/components/iconify";

import { isPlaceholderGatewayUrl } from "../../mcp/connect/clientInstalls";
import { mcpEndpoint } from "../../mcp/virtual/virtualServers";
import { GATEWAY_MONO } from "../../utils/fonts";
import { PLACEHOLDER_BASE_URL } from "../../utils/snippetBaseUrl";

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
  return mcpEndpoint(originBase, slug) || `${PLACEHOLDER_BASE_URL.replace(/\/v1$/, "")}/mcp/v/${slug}`;
}

export default function ManagedMcpEndpointCard({
  appName,
  appId,
  endpoint,
  baseUrl,
  gatewaySynced = true,
}) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  const [copied, setCopied] = useState(false);
  const timerRef = useRef(null);

  const slug = endpoint?.slug || appId;
  const endpointUrl = resolvePerAppEndpointUrl({ endpoint, baseUrl, appId });
  const isPlaceholder = isPlaceholderGatewayUrl(endpointUrl);

  useEffect(() => () => window.clearTimeout(timerRef.current), []);
  useEffect(() => setCopied(false), [endpointUrl]);

  const handleCopy = async () => {
    try {
      if (navigator?.clipboard?.writeText) {
        await navigator.clipboard.writeText(endpointUrl);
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
      aria-label={`Your ${appName} MCP endpoint`}
      data-testid="managed-mcp-endpoint-card"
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
        <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
          <Box
            sx={{
              width: 28,
              height: 28,
              borderRadius: 1,
              display: "inline-flex",
              alignItems: "center",
              justifyContent: "center",
              bgcolor: alpha(theme.palette.primary.main, isDark ? 0.18 : 0.1),
              color: "primary.main",
              flexShrink: 0,
            }}
          >
            <Iconify icon="solar:link-round-linear" width={15} />
          </Box>
          <Box>
            <Typography
              component="h2"
              typography="s1"
              fontWeight="fontWeightSemiBold"
              color="text.primary"
            >
              {`Your ${appName} MCP endpoint`}
            </Typography>
            <Typography typography="s3" color="text.secondary">
              {`Only ${appName}'s tools are served here.`}
            </Typography>
          </Box>
        </Box>

        <Box
          component="span"
          sx={{
            display: "inline-flex",
            alignItems: "center",
            gap: 0.5,
            px: 1,
            py: 0.25,
            borderRadius: "9999px",
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.default",
            color: "text.secondary",
            typography: "s3",
          }}
        >
          Streamable HTTP
        </Box>
      </Box>

      {/* Endpoint URL + 1-click Copy */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 1,
          p: 0.75,
          pl: 1.5,
          borderRadius: 1.25,
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.default",
          minWidth: 0,
        }}
      >
        <Typography
          component="code"
          data-testid="managed-mcp-endpoint-url"
          sx={{
            flex: 1,
            minWidth: 0,
            fontFamily: GATEWAY_MONO,
            typography: "s2",
            color: "text.primary",
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
        >
          {endpointUrl}
        </Typography>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={isPlaceholder}
          data-testid="managed-mcp-copy-url-btn"
          startIcon={
            <Iconify
              icon={
                copied ? "solar:check-circle-bold" : "solar:copy-linear"
              }
              width={14}
            />
          }
          onClick={handleCopy}
          sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
        >
          {copied ? "Copied" : "Copy URL"}
        </Button>
      </Box>

      {gatewaySynced === false && (
        <Alert
          severity="warning"
          data-testid="managed-mcp-gateway-unsynced-alert"
        >
          Saved, waiting for gateway. Tool calls will start serving at this
          endpoint as soon as your gateway finishes syncing.
        </Alert>
      )}

      {/* Compact endpoint capability pills */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          flexWrap: "wrap",
          gap: 1.5,
        }}
      >
        <Typography typography="s3" color="text.secondary">
          Slug:{" "}
          <Box
            component="code"
            sx={{ fontFamily: GATEWAY_MONO, color: "text.primary" }}
          >
            {`/mcp/v/${slug}`}
          </Box>
        </Typography>
        <Typography typography="s3" color="text.secondary">
          Client auth:{" "}
          <Box component="span" sx={{ color: "text.primary", fontWeight: 500 }}>
            {endpoint?.client_oauth_enabled !== false
              ? "OAuth 2.1 + Scoped API key"
              : "Scoped API key"}
          </Box>
        </Typography>
        {isPlaceholder && (
          <Typography typography="s3" color="warning.main">
            Replace YOUR_GATEWAY_URL with your gateway&apos;s address.
          </Typography>
        )}
      </Box>
    </Box>
  );
}

ManagedMcpEndpointCard.propTypes = {
  appName: PropTypes.string.isRequired,
  appId: PropTypes.string.isRequired,
  endpoint: PropTypes.shape({
    url: PropTypes.string,
    slug: PropTypes.string,
    virtual_server_id: PropTypes.string,
    client_oauth_enabled: PropTypes.bool,
  }),
  baseUrl: PropTypes.string,
  gatewaySynced: PropTypes.bool,
};
