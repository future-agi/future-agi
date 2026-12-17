import React, { useMemo } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import ButtonBase from "@mui/material/ButtonBase";
import Typography from "@mui/material/Typography";
import { alpha } from "@mui/material/styles";
import MetricStrip from "src/components/metric-strip";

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

const readyHint = (ready, total) =>
  typeof ready === "number" && ready >= 0 && ready < total
    ? `${ready.toLocaleString()} ready`
    : undefined;

// The catalog's real numbers, once, in the design system's metric strip.
export function MarketplaceMetricsStrip({
  totalApps,
  uniqueApps = null,
  connectableApps = null,
  connectionMethods = null,
  readyConnectionMethods = null,
  verifiedCount = 0,
  totalTools,
  connectedCount = 0,
}) {
  if (!totalApps) return null;
  const appTotal =
    typeof uniqueApps === "number" && uniqueApps > 0 ? uniqueApps : totalApps;
  const methodTotal =
    typeof connectionMethods === "number" && connectionMethods > 0
      ? connectionMethods
      : 0;
  const items = [
    {
      key: "apps",
      label: "Apps",
      value: appTotal.toLocaleString(),
      hint: readyHint(connectableApps, appTotal),
    },
    ...(methodTotal > 0
      ? [
          {
            key: "methods",
            label: "Connection methods",
            value: methodTotal.toLocaleString(),
            hint: readyHint(readyConnectionMethods, methodTotal),
          },
        ]
      : []),
    ...(verifiedCount > 0
      ? [
          {
            key: "verified",
            label: "Verified",
            value: verifiedCount.toLocaleString(),
          },
        ]
      : []),
    ...(totalTools > 0
      ? [
          {
            key: "tools",
            label: "Tool schemas",
            value: totalTools.toLocaleString(),
          },
        ]
      : []),
    ...(connectedCount > 0
      ? [
          {
            key: "connected",
            label: "Connected",
            value: connectedCount.toLocaleString(),
          },
        ]
      : []),
  ];

  return (
    <Box
      aria-label="Catalog at a glance"
      role="group"
      data-testid="connectors-metrics-strip"
    >
      <MetricStrip items={items} wrap />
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
          sx={{ color: "primary.main" }}
          aria-hidden
        />
        <Typography
          component="h2"
          typography="s2"
          fontWeight={600}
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
              sx={(theme) => ({
                display: "flex",
                alignItems: "center",
                gap: 1.25,
                p: 1.125,
                borderRadius: 1.25,
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.paper",
                textAlign: "left",
                minWidth: 0,
                transition:
                  "border-color 140ms ease, background-color 140ms ease",
                "&:hover": {
                  borderColor: "text.secondary",
                  bgcolor: alpha(
                    theme.palette.primary.main,
                    theme.palette.mode === "dark" ? 0.08 : 0.03,
                  ),
                },
                "&:focus-visible": {
                  outline: "2px solid",
                  outlineColor: "border.focus",
                  outlineOffset: 2,
                },
              })}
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
