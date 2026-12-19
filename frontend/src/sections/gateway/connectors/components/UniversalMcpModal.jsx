import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Alert from "@mui/material/Alert";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import FormControl from "@mui/material/FormControl";
import FormControlLabel from "@mui/material/FormControlLabel";
import InputLabel from "@mui/material/InputLabel";
import MenuItem from "@mui/material/MenuItem";
import Radio from "@mui/material/Radio";
import RadioGroup from "@mui/material/RadioGroup";
import Select from "@mui/material/Select";
import Tab from "@mui/material/Tab";
import TextField from "@mui/material/TextField";
import { CustomTabs } from "src/components/tabs/tabs";
import Typography from "@mui/material/Typography";
import { alpha, useTheme } from "@mui/material/styles";

import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";

import { GATEWAY_MONO } from "../../utils/fonts";
import { isPlaceholderGatewayUrl } from "../../mcp/connect/clientInstalls";
import {
  buildMcpEndpointUrl,
  buildUniversalClientSnippet,
  omegaOAuthEndpoints,
  resolveEffectiveMcpEndpoint,
  validOmegaClientId,
} from "./universalMcpExposure";

const CLIENT_TABS = [
  { id: "claude-code", label: "Claude Code" },
  { id: "cursor", label: "Cursor" },
  { id: "windsurf", label: "Windsurf" },
  { id: "vscode", label: "VS Code" },
  { id: "codex", label: "Codex" },
  { id: "omega-cli", label: "Omega CLI" },
  { id: "sdk", label: "Python / TS SDK" },
];

export default function UniversalMcpModal({
  open,
  onClose,
  baseUrl,
  personalCount = 0,
  workspaceCount = 0,
  personalTools = 0,
  workspaceTools = 0,
  hasUnknownInventoryTools = false,
  mcpConfig = undefined,
  mcpConfigLoading = false,
  mcpConfigError = false,
  clientOAuthEnabled = undefined,
  oauthMetadata = null,
  oauthMetadataLoading = false,
  gatewayKeys = [],
  connectedApps = [],
  virtualServersEnabled = true,
  onCreateVirtualServer = null,
}) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  const [authMode, setAuthMode] = useState(() =>
    clientOAuthEnabled === true ? "oauth" : "token",
  );
  const [visibility, setVisibility] = useState("all");
  const [clientTab, setClientTab] = useState("claude-code");
  const [selectedKeyId, setSelectedKeyId] = useState("");
  const [selectedVirtualSlug, setSelectedVirtualSlug] = useState("");
  const [copiedKey, setCopiedKey] = useState(null);
  const [omegaClientId, setOmegaClientId] = useState("");

  const hasExposureProps =
    mcpConfig !== undefined || mcpConfigLoading || mcpConfigError;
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

  const urlIsPlaceholder =
    Boolean(baseUrl?.isPlaceholder) || isPlaceholderGatewayUrl(mcpUrl);

  const inventoryTools = personalTools + workspaceTools;

  const inventorySummary = useMemo(() => {
    const toolsText = hasUnknownInventoryTools
      ? "unknown tools"
      : `${inventoryTools.toLocaleString()} ${inventoryTools === 1 ? "tool" : "tools"}`;
    return `Connected inventory: ${personalCount} Personal + ${workspaceCount} Workspace apps · ${toolsText}`;
  }, [personalCount, workspaceCount, inventoryTools, hasUnknownInventoryTools]);

  const legacyExposedTools =
    visibility === "workspace"
      ? workspaceTools
      : personalTools + workspaceTools;

  const exposedTools = hasExposureProps
    ? hasGatewayConfig
      ? resolvedEndpoint?.effectiveTools ?? null
      : null
    : legacyExposedTools;

  const exposureSummary = useMemo(() => {
    if (!hasExposureProps) {
      const toolsText = `${legacyExposedTools.toLocaleString()} ${legacyExposedTools === 1 ? "tool" : "tools"}`;
      if (visibility === "workspace") {
        return `Exposes ${workspaceCount} Workspace ${workspaceCount === 1 ? "app" : "apps"} · ${toolsText}`;
      }
      return `Exposes ${personalCount} Personal + ${workspaceCount} Workspace apps · ${toolsText}`;
    }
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
    hasExposureProps,
    hasGatewayConfig,
    mcpConfigLoading,
    mcpConfigError,
    resolvedEndpoint,
    exposedTools,
    legacyExposedTools,
    visibility,
    personalCount,
    workspaceCount,
  ]);

  const showOAuthOption =
    clientOAuthEnabled === undefined
      ? !hasExposureProps
      : Boolean(clientOAuthEnabled);
  const effectiveAuthMode = showOAuthOption ? authMode : "token";

  const snippet = useMemo(
    () =>
      buildUniversalClientSnippet({
        clientId: clientTab,
        mcpUrl,
        authMode: effectiveAuthMode,
        visibility: hasExposureProps ? undefined : visibility,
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
      hasExposureProps,
      visibility,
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
              disabled={urlIsPlaceholder}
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

          {urlIsPlaceholder && (
            <Alert
              severity="info"
              data-testid="universal-mcp-placeholder-notice"
            >
              The gateway URL is not configured yet. Set a reachable gateway
              address before copying this endpoint or client snippet.
            </Alert>
          )}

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
                      const keyId = item.gatewayKeyId;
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
                    <MenuItem value="">
                      Unified /mcp (key or org default)
                    </MenuItem>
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
                      {`Use /mcp/v/${vs.slug} (${vs.toolCount === null ? "unknown tools" : `${vs.toolCount} ${vs.toolCount === 1 ? "tool" : "tools"}`})`}
                    </Button>
                  ))}
                {virtualServersEnabled &&
                  typeof onCreateVirtualServer === "function" && (
                    <Button
                      size="small"
                      variant="contained"
                      color="primary"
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
          <RadioGroup
            aria-label="Universal MCP authentication mode"
            value={effectiveAuthMode}
            onChange={(event) => setAuthMode(event.target.value)}
            sx={{
              display: "grid",
              gridTemplateColumns: { xs: "1fr", sm: "1fr 1fr" },
              gap: 1.25,
            }}
          >
            {[
              ...(showOAuthOption
                ? [
                    {
                      id: "oauth",
                      title: "Sign in with OAuth (Recommended)",
                      icon: "solar:shield-keyhole-linear",
                      description:
                        "Paste just the MCP URL into Claude Code, Cursor, or Windsurf and sign in via browser OAuth 2.1.",
                    },
                  ]
                : []),
              {
                id: "token",
                title: showOAuthOption
                  ? "API Key / Scoped Token"
                  : "API Key / Scoped Token (Recommended)",
                icon: "solar:key-minimalistic-linear",
                description:
                  "Authenticate with a scoped Future AGI gateway key via Authorization: Bearer header.",
              },
            ].map((item) => {
              const selected = effectiveAuthMode === item.id;
              return (
                <FormControlLabel
                  key={item.id}
                  value={item.id}
                  data-testid={`universal-mcp-auth-${item.id}`}
                  control={<Radio size="small" />}
                  labelPlacement="start"
                  label={
                    <Box
                      component="span"
                      sx={{
                        display: "flex",
                        flexDirection: "column",
                        alignItems: "flex-start",
                        gap: 0.65,
                        minWidth: 0,
                      }}
                    >
                      <Box
                        component="span"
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
                        <Typography
                          component="span"
                          typography="s2"
                          fontWeight={600}
                        >
                          {item.title}
                        </Typography>
                      </Box>
                      <Typography
                        component="span"
                        typography="s3"
                        color="text.secondary"
                        sx={{ lineHeight: 1.45 }}
                      >
                        {item.description}
                      </Typography>
                    </Box>
                  }
                  sx={{
                    m: 0,
                    alignItems: "flex-start",
                    justifyContent: "space-between",
                    gap: 1,
                    p: 1.35,
                    borderRadius: 1.5,
                    border: "1px solid",
                    borderColor: selected ? "primary.main" : "divider",
                    bgcolor: selected
                      ? alpha(theme.palette.primary.main, isDark ? 0.14 : 0.06)
                      : "background.paper",
                    transition: "all 130ms ease",
                    "& .MuiFormControlLabel-label": { flex: 1, minWidth: 0 },
                    "& .MuiRadio-root": { p: 0.25 },
                    "&:has(input:focus-visible)": {
                      outline: "2px solid",
                      outlineColor: "primary.main",
                      outlineOffset: 2,
                    },
                  }}
                />
              );
            })}
          </RadioGroup>
        </Box>

        {/* 3. Connection Visibility Scope Toggle */}
        {!hasExposureProps && (
          <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
            <Typography typography="s2" fontWeight={600} color="text.primary">
              Connection visibility scope
            </Typography>
            <RadioGroup
              row
              aria-label="Universal MCP connection visibility"
              value={visibility}
              onChange={(event) => setVisibility(event.target.value)}
              sx={{ columnGap: 2, rowGap: 0.5 }}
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
              ].map((opt) => (
                <FormControlLabel
                  key={opt.id}
                  value={opt.id}
                  data-testid={`universal-mcp-scope-${opt.id}`}
                  control={<Radio size="small" />}
                  label={opt.label}
                  sx={{ m: 0, fontVariantNumeric: "tabular-nums" }}
                />
              ))}
            </RadioGroup>
          </Box>
        )}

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
            <CustomTabs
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
            </CustomTabs>

            <Button
              size="small"
              variant="text"
              data-testid="copy-universal-mcp-snippet-btn"
              disabled={urlIsPlaceholder}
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
                    ? "Client IDs cannot contain spaces, quotes, !, $, ` or \\."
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
              fontSize: 12,
              lineHeight: 1.6,
              overflowX: "auto",
              bgcolor: "background.neutral",
              color: "text.primary",
            }}
          >
            <Box component="code" sx={{ fontFamily: GATEWAY_MONO }}>
              {snippet}
            </Box>
          </Box>
        </Box>
      </DialogContent>
    </ClosableDialog>
  );
}

UniversalMcpModal.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  baseUrl: PropTypes.oneOfType([
    PropTypes.string,
    PropTypes.shape({ url: PropTypes.string, isPlaceholder: PropTypes.bool }),
  ]),
  personalCount: PropTypes.number,
  workspaceCount: PropTypes.number,
  personalTools: PropTypes.number,
  workspaceTools: PropTypes.number,
  hasUnknownInventoryTools: PropTypes.bool,
  mcpConfig: PropTypes.shape({
    servers: PropTypes.object,
    virtual_servers: PropTypes.object,
  }),
  mcpConfigLoading: PropTypes.bool,
  mcpConfigError: PropTypes.bool,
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
