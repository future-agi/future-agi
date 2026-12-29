import React, { useMemo } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import ButtonBase from "@mui/material/ButtonBase";
import CircularProgress from "@mui/material/CircularProgress";
import Typography from "@mui/material/Typography";
import { alpha, useTheme } from "@mui/material/styles";

import Iconify from "src/components/iconify";

import { GatewayIcon } from "../../shell/gateway-icons";
import {
  APP_STATUS,
  appOneClickMode,
  appToolCount,
  categoryLabel,
  isInstantApp,
} from "../catalog-model";
import {
  INSTANT_CONNECTOR_SLUGS,
  POPULAR_CONNECTOR_SLUGS,
} from "../task-intents";
import AppLogo from "./AppLogo";

const MAX_POPULAR = 12;
const MAX_INSTANT = 10;

const FOCUS_SX = {
  outline: "2px solid",
  outlineColor: "border.focus",
  outlineOffset: 2,
};

export function MarketplaceMetricsStrip({
  totalApps,
  uniqueApps = null,
  connectableApps = null,
  connectionMethods = null,
  readyConnectionMethods = null,
  verifiedCount = 0,
  totalTools,
  connectedCount = 0,
  upstreamOAuth = true,
  isComplete = true,
}) {
  if (!totalApps) return null;
  const appTotal =
    typeof uniqueApps === "number" && uniqueApps > 0 ? uniqueApps : totalApps;
  const appNoun = appTotal === 1 ? "unique app" : "unique apps";
  const suffix = isComplete ? "" : "+";
  const partialTag = isComplete ? "" : " (loading catalog…)";
  const connectorLabel =
    typeof connectableApps === "number" &&
    connectableApps >= 0 &&
    connectableApps < appTotal
      ? `${connectableApps.toLocaleString()}${suffix} ready · ${appTotal.toLocaleString()}${suffix} ${appNoun}${partialTag}`
      : `${appTotal.toLocaleString()}${suffix} ${appNoun}${partialTag}`;
  const methodTotal =
    typeof connectionMethods === "number" && connectionMethods > 0
      ? connectionMethods
      : 0;
  const methodNoun =
    methodTotal === 1 ? "connection method" : "connection methods";
  const methodLabel =
    methodTotal > 0
      ? typeof readyConnectionMethods === "number" &&
        readyConnectionMethods >= 0 &&
        readyConnectionMethods < methodTotal
        ? `${readyConnectionMethods.toLocaleString()}${suffix} ready · ${methodTotal.toLocaleString()}${suffix} ${methodNoun}${partialTag}`
        : `${methodTotal.toLocaleString()}${suffix} ${methodNoun}${partialTag}`
      : null;
  const items = [
    {
      icon: "integrations",
      label: connectorLabel,
      color: "text.secondary",
    },
    ...(methodLabel
      ? [
          {
            icon: "routing",
            label: methodLabel,
            color: "text.secondary",
          },
        ]
      : []),
    ...(verifiedCount > 0
      ? [
          {
            icon: "guardrails",
            label: `${verifiedCount.toLocaleString()} verified`,
            color: "text.secondary",
          },
        ]
      : []),
    ...(totalTools > 0
      ? [
          {
            icon: "cache",
            label: `${totalTools.toLocaleString()} catalog tool schemas`,
            color: "text.secondary",
          },
        ]
      : []),
    {
      icon: "keys",
      label: upstreamOAuth ? "OAuth 2.0 + API key" : "Encrypted API key vault",
      color: "text.secondary",
    },
    {
      icon: "routing",
      label: "Virtual MCP",
      color: "text.secondary",
    },
    ...(connectedCount > 0
      ? [
          {
            icon: "guardrails",
            label: `${connectedCount} connected`,
            color: "status.success.fg",
          },
        ]
      : []),
  ];

  return (
    <Box
      component="ul"
      aria-label="Catalog at a glance"
      data-testid="connectors-metrics-strip"
      sx={{
        display: "flex",
        flexWrap: "wrap",
        alignItems: "center",
        gap: 0.75,
        m: 0,
        mt: -0.5,
        p: 0,
        minWidth: 0,
        listStyle: "none",
      }}
    >
      {items.map((item) => (
        <Box
          component="li"
          key={item.label}
          sx={{
            display: "inline-flex",
            alignItems: "center",
            gap: 0.75,
            minWidth: 0,
            maxWidth: "100%",
            height: 24,
            px: 1.25,
            borderRadius: "9999px",
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.neutral",
            color: "text.primary",
          }}
        >
          <GatewayIcon
            name={item.icon}
            size={13}
            sx={{ color: item.color, flexShrink: 0 }}
            aria-hidden
          />
          <Typography
            component="span"
            typography="s3"
            fontWeight={500}
            color="text.primary"
            sx={{
              fontVariantNumeric: "tabular-nums",
              whiteSpace: "nowrap",
              overflow: "hidden",
              textOverflow: "ellipsis",
            }}
          >
            {item.label}
          </Typography>
        </Box>
      ))}
    </Box>
  );
}

MarketplaceMetricsStrip.propTypes = {
  totalApps: PropTypes.number.isRequired,
  uniqueApps: PropTypes.number,
  connectableApps: PropTypes.number,
  connectionMethods: PropTypes.number,
  readyConnectionMethods: PropTypes.number,
  verifiedCount: PropTypes.number,
  totalTools: PropTypes.number.isRequired,
  connectedCount: PropTypes.number,
  upstreamOAuth: PropTypes.bool,
  isComplete: PropTypes.bool,
};

function StripConnectorCard({
  app,
  connected,
  canConnect,
  switchState,
  connecting,
  instantStyle = false,
  testIdPrefix,
  onOpen,
  onQuickConnect,
  onTryTool,
}) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  const tools = appToolCount(app);
  const oneClickMode = appOneClickMode(app);
  const isDirectOneClick =
    canConnect &&
    switchState !== "off" &&
    !connected &&
    Boolean(oneClickMode) &&
    typeof onQuickConnect === "function";
  const isEnableAction =
    instantStyle || oneClickMode === "instant" || oneClickMode === "no_auth";
  const subtitle =
    tools > 0
      ? `${tools} ${tools === 1 ? "tool" : "tools"}`
      : categoryLabel(app.ee_category);

  const handleAction = (event) => {
    event.stopPropagation();
    if (connected) {
      if (typeof onTryTool === "function") onTryTool(app);
      else onOpen(app);
      return;
    }
    if (isDirectOneClick) {
      onQuickConnect(app);
      return;
    }
    onOpen(app);
  };

  return (
    <Box
      data-testid={`${testIdPrefix}-${app.id}`}
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        gap: 1,
        p: 1.25,
        borderRadius: 1.25,
        border: "1px solid",
        borderColor: connected
          ? alpha(theme.palette.success.main, 0.45)
          : "divider",
        bgcolor: "background.paper",
        minWidth: 0,
        transition: "border-color 140ms ease, background-color 140ms ease",
        "&:hover": {
          borderColor: connected ? "success.main" : "border.strong",
          bgcolor: alpha(
            theme.palette.primary.main,
            isDark ? 0.06 : 0.025,
          ),
        },
      }}
    >
      <ButtonBase
        type="button"
        onClick={() => onOpen(app)}
        aria-label={`Open ${app.name} details`}
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 1,
          minWidth: 0,
          flex: 1,
          textAlign: "left",
          borderRadius: 0.75,
          "&:focus-visible": FOCUS_SX,
        }}
      >
        <AppLogo app={app} size={32} />
        <Box sx={{ minWidth: 0, flex: 1 }}>
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 0.5,
              minWidth: 0,
            }}
          >
            <Typography
              typography="s2"
              fontWeight={600}
              color="text.primary"
              noWrap
            >
              {app.name}
            </Typography>
            {connected && (
              <Box
                aria-label="Connected"
                sx={{
                  width: 6,
                  height: 6,
                  borderRadius: "50%",
                  bgcolor: "success.main",
                  flexShrink: 0,
                }}
              />
            )}
          </Box>
          <Typography typography="s3" color="text.secondary" noWrap>
            {connected
              ? "Connected"
              : instantStyle || oneClickMode === "instant"
                ? `Instant · ${subtitle}`
                : subtitle}
          </Typography>
        </Box>
      </ButtonBase>

      {connected ? (
        <Button
          size="small"
          variant="outlined"
          color="success"
          data-testid={`${testIdPrefix}-try-${app.id}`}
          aria-label={`Try a tool for ${app.name}`}
          onClick={handleAction}
          sx={{
            flexShrink: 0,
            whiteSpace: "nowrap",
            "&:focus-visible": FOCUS_SX,
          }}
        >
          Try
        </Button>
      ) : canConnect && switchState !== "off" ? (
        <Button
          size="small"
          variant="outlined"
          color="primary"
          disabled={connecting}
          data-testid={`${testIdPrefix}-connect-${app.id}`}
          aria-label={`${isEnableAction ? "Enable" : "Connect"} ${app.name}`}
          onClick={handleAction}
          startIcon={
            connecting ? (
              <CircularProgress size={12} color="inherit" />
            ) : isEnableAction ? (
              <Iconify icon="solar:bolt-linear" width={13} />
            ) : undefined
          }
          sx={{
            flexShrink: 0,
            whiteSpace: "nowrap",
            "&:focus-visible": FOCUS_SX,
          }}
        >
          {connecting
            ? isEnableAction
              ? "Enabling…"
              : "Connecting…"
            : isEnableAction
              ? "Enable"
              : "Connect"}
        </Button>
      ) : null}
    </Box>
  );
}

StripConnectorCard.propTypes = {
  app: PropTypes.object.isRequired,
  connected: PropTypes.bool,
  canConnect: PropTypes.bool,
  switchState: PropTypes.string,
  connecting: PropTypes.bool,
  instantStyle: PropTypes.bool,
  testIdPrefix: PropTypes.string.isRequired,
  onOpen: PropTypes.func.isRequired,
  onQuickConnect: PropTypes.func,
  onTryTool: PropTypes.func,
};

export default function PopularConnectorsStrip({
  apps,
  readinessByApp,
  recentlyConnectedIds,
  canConnect = false,
  switchState = "on",
  connectingAppId = null,
  onOpen,
  onQuickConnect,
  onTryTool,
}) {
  const popular = useMemo(() => {
    const byId = new Map();
    for (const app of apps || []) {
      if (!app) continue;
      if (app.id && !byId.has(app.id)) byId.set(app.id, app);
      if (app.canonicalId && !byId.has(app.canonicalId))
        byId.set(app.canonicalId, app);
      for (const vid of app.variantIds || []) {
        if (vid && !byId.has(vid)) byId.set(vid, app);
      }
    }
    const matched = [];
    const seen = new Set();
    for (const slug of POPULAR_CONNECTOR_SLUGS) {
      const app = byId.get(slug);
      if (app && !seen.has(app.id) && app.status !== APP_STATUS.COMING_SOON) {
        matched.push(app);
        seen.add(app.id);
      }
      if (matched.length >= MAX_POPULAR) break;
    }
    return matched;
  }, [apps]);

  if (popular.length < 3) return null;

  return (
    <Box
      component="section"
      aria-label="Popular 1-click apps"
      data-testid="popular-connectors-strip"
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 1,
        minWidth: 0,
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 1,
        }}
      >
        <Box sx={{ display: "flex", alignItems: "center", gap: 0.75 }}>
          <Iconify
            icon="solar:stars-minimalistic-linear"
            width={15}
            sx={{ color: "primary.main" }}
          />
          <Typography
            component="h2"
            typography="s2"
            fontWeight="fontWeightMedium"
            color="text.primary"
          >
            Popular apps · 1-Click Connect
          </Typography>
        </Box>
      </Box>
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "1fr",
            sm: "repeat(2, minmax(0, 1fr))",
            md: "repeat(3, minmax(0, 1fr))",
            lg: "repeat(4, minmax(0, 1fr))",
          },
          gap: 1,
        }}
      >
        {popular.map((app) => {
          const connected =
            readinessByApp?.get(app.id)?.status === APP_STATUS.CONNECTED ||
            Boolean(recentlyConnectedIds?.has(app.id));
          return (
            <StripConnectorCard
              key={app.id}
              app={app}
              connected={connected}
              canConnect={canConnect}
              switchState={switchState}
              connecting={connectingAppId === app.id}
              testIdPrefix="popular-app"
              onOpen={onOpen}
              onQuickConnect={onQuickConnect}
              onTryTool={onTryTool}
            />
          );
        })}
      </Box>
    </Box>
  );
}

PopularConnectorsStrip.propTypes = {
  apps: PropTypes.array.isRequired,
  readinessByApp: PropTypes.instanceOf(Map),
  recentlyConnectedIds: PropTypes.instanceOf(Set),
  canConnect: PropTypes.bool,
  switchState: PropTypes.string,
  connectingAppId: PropTypes.string,
  onOpen: PropTypes.func.isRequired,
  onQuickConnect: PropTypes.func,
  onTryTool: PropTypes.func,
};

export function InstantConnectorsStrip({
  apps,
  readinessByApp,
  recentlyConnectedIds,
  canConnect = false,
  switchState = "on",
  connectingAppId = null,
  onOpen,
  onQuickConnect,
  onTryTool,
  onViewAll,
}) {
  const { instantApps, totalInstant } = useMemo(() => {
    const allInstant = (apps || []).filter((app) => isInstantApp(app));
    const byId = new Map();
    for (const app of allInstant) {
      if (app.id && !byId.has(app.id)) byId.set(app.id, app);
      if (app.canonicalId && !byId.has(app.canonicalId))
        byId.set(app.canonicalId, app);
    }
    const ordered = [];
    const seen = new Set();
    for (const slug of INSTANT_CONNECTOR_SLUGS) {
      const app = byId.get(slug);
      if (app && !seen.has(app.id)) {
        ordered.push(app);
        seen.add(app.id);
      }
      if (ordered.length >= MAX_INSTANT) break;
    }
    for (const app of allInstant) {
      if (ordered.length >= MAX_INSTANT) break;
      if (!seen.has(app.id)) {
        ordered.push(app);
        seen.add(app.id);
      }
    }
    return { instantApps: ordered, totalInstant: allInstant.length };
  }, [apps]);

  if (instantApps.length === 0) return null;

  return (
    <Box
      component="section"
      aria-label="Instant zero-key apps"
      data-testid="instant-connectors-strip"
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 1,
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
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            flexWrap: "wrap",
            gap: 0.75,
          }}
        >
          <Iconify
            icon="solar:bolt-linear"
            width={15}
            sx={{ color: "warning.main" }}
          />
          <Typography
            component="h2"
            typography="s2"
            fontWeight="fontWeightMedium"
            color="text.primary"
          >
            Instant · Zero API Keys ({totalInstant})
          </Typography>
          <Typography typography="s3" color="text.secondary">
            No sign-ups or API keys — billed from wallet/credits
          </Typography>
        </Box>
        {typeof onViewAll === "function" && totalInstant > instantApps.length && (
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            data-testid="instant-strip-view-all-btn"
            onClick={onViewAll}
            sx={{ whiteSpace: "nowrap" }}
          >
            View all ({totalInstant})
          </Button>
        )}
      </Box>
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "1fr",
            sm: "repeat(2, minmax(0, 1fr))",
            md: "repeat(3, minmax(0, 1fr))",
            lg: "repeat(4, minmax(0, 1fr))",
          },
          gap: 1,
        }}
      >
        {instantApps.map((app) => {
          const connected =
            readinessByApp?.get(app.id)?.status === APP_STATUS.CONNECTED ||
            Boolean(recentlyConnectedIds?.has(app.id));
          return (
            <StripConnectorCard
              key={app.id}
              app={app}
              connected={connected}
              canConnect={canConnect}
              switchState={switchState}
              connecting={connectingAppId === app.id}
              instantStyle
              testIdPrefix="instant-app"
              onOpen={onOpen}
              onQuickConnect={onQuickConnect}
              onTryTool={onTryTool}
            />
          );
        })}
      </Box>
    </Box>
  );
}

InstantConnectorsStrip.propTypes = {
  apps: PropTypes.array.isRequired,
  readinessByApp: PropTypes.instanceOf(Map),
  recentlyConnectedIds: PropTypes.instanceOf(Set),
  canConnect: PropTypes.bool,
  switchState: PropTypes.string,
  connectingAppId: PropTypes.string,
  onOpen: PropTypes.func.isRequired,
  onQuickConnect: PropTypes.func,
  onTryTool: PropTypes.func,
  onViewAll: PropTypes.func,
};
