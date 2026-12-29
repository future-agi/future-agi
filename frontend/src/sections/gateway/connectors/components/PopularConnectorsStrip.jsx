import React, { useMemo } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import ButtonBase from "@mui/material/ButtonBase";
import Typography from "@mui/material/Typography";

import { GatewayIcon } from "../../shell/gateway-icons";
import { APP_STATUS, appToolCount, categoryLabel } from "../catalog-model";
import AppLogo from "./AppLogo";

const POPULAR_SLUGS = [
  "github",
  "slack",
  "linear",
  "notion",
  "jira",
  "salesforce",
  "hubspot",
  "stripe",
  "postgres",
  "supabase",
  "gmail",
  "google-calendar",
  "google-drive",
  "figma",
  "datadog",
];

const MAX_POPULAR = 10;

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

  // A compact inline row under the page subtitle: flat neutral pills using
  // theme tokens; only live connected status carries a status colour.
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

export default function PopularConnectorsStrip({
  apps,
  readinessByApp,
  onOpen,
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
    for (const slug of POPULAR_SLUGS) {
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
      data-testid="popular-connectors-strip"
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 1,
        minWidth: 0,
      }}
    >
      <Box sx={{ display: "flex", alignItems: "center", gap: 0.75 }}>
        <GatewayIcon
          name="cache"
          size={15}
          sx={{ color: "text.secondary" }}
          aria-hidden
        />
        <Typography
          component="h2"
          typography="s2"
          fontWeight="fontWeightMedium"
          color="text.primary"
        >
          Popular enterprise apps
        </Typography>
      </Box>
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "repeat(2, minmax(0, 1fr))",
            sm: "repeat(3, minmax(0, 1fr))",
            md: "repeat(5, minmax(0, 1fr))",
          },
          gap: 1,
        }}
      >
        {popular.map((app) => {
          const tools = appToolCount(app);
          const connected =
            readinessByApp?.get(app.id)?.status === APP_STATUS.CONNECTED;
          const subtitle =
            tools > 0
              ? `${tools} ${tools === 1 ? "tool" : "tools"}`
              : categoryLabel(app.ee_category);
          return (
            <ButtonBase
              key={app.id}
              type="button"
              data-testid={`popular-app-${app.id}`}
              onClick={() => onOpen(app)}
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 1.25,
                p: 1.25,
                borderRadius: 1,
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.paper",
                textAlign: "left",
                minWidth: 0,
                transition:
                  "border-color 140ms ease, background-color 140ms ease",
                "&:hover": {
                  borderColor: "text.secondary",
                  bgcolor: "action.hover",
                },
                "&:focus-visible": {
                  outline: "2px solid",
                  outlineColor: "border.focus",
                  outlineOffset: 2,
                },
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
                    fontWeight={500}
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
                  {subtitle}
                </Typography>
              </Box>
            </ButtonBase>
          );
        })}
      </Box>
    </Box>
  );
}

PopularConnectorsStrip.propTypes = {
  apps: PropTypes.array.isRequired,
  readinessByApp: PropTypes.instanceOf(Map),
  onOpen: PropTypes.func.isRequired,
};
