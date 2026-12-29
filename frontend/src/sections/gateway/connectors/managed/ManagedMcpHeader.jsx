import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";
import { alpha, useTheme } from "@mui/material/styles";

import Iconify from "src/components/iconify";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";

import { GatewayStatusChip } from "../../components/frame";
import AppLogo from "../components/AppLogo";
import { FutureAgiMark } from "../components/BrandedRedirectOverlay";

export const POSTURE_BADGES = {
  platform_key: {
    label: "Managed by Future AGI",
    icon: "solar:shield-check-bold",
    accent: "primary",
    detail: "Future AGI manages credentials and routing for this MCP server.",
  },
  platform_oauth: {
    label: "Managed by Future AGI",
    icon: "solar:shield-check-bold",
    accent: "primary",
    detail: "Future AGI manages OAuth sign-in, token refresh, and tool routing.",
  },
  dcr: {
    label: "Served through Future AGI",
    icon: "solar:cloud-check-linear",
    accent: "info",
    detail: "Registered dynamically and served through your Future AGI gateway.",
  },
  no_auth: {
    label: "Served through Future AGI",
    icon: "solar:cloud-check-linear",
    accent: "info",
    detail: "Zero-key connector served through your Future AGI gateway.",
  },
  org_oauth: {
    label: "Your credentials, served through Future AGI",
    icon: "solar:lock-keyhole-bold",
    accent: "neutral",
    detail: "Uses your organization's OAuth app, guarded and served by Future AGI.",
  },
  api_key: {
    label: "Your credentials, served through Future AGI",
    icon: "solar:key-minimalistic-linear",
    accent: "neutral",
    detail: "Encrypted in Future AGI's vault and served through your gateway.",
  },
};

export function postureMeta(posture) {
  return POSTURE_BADGES[posture] || POSTURE_BADGES.platform_oauth;
}

export function connectionStatusMeta(state, gatewaySynced = true) {
  if (gatewaySynced === false || state === "not_synced") {
    return {
      tone: "warning",
      label: "Saved, waiting for gateway",
    };
  }
  if (state === "needs_sign_in") {
    return {
      tone: "warning",
      label: "Needs sign-in",
    };
  }
  if (state === "disabled") {
    return {
      tone: "neutral",
      label: "Disabled",
    };
  }
  return {
    tone: "healthy",
    label: "Connected",
  };
}

export default function ManagedMcpHeader({
  app,
  catalogApp,
  posture,
  connectionState,
  gatewaySynced = true,
  toolsCount = 0,
}) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  const badge = postureMeta(posture);
  const status = connectionStatusMeta(connectionState, gatewaySynced);
  const logoApp = catalogApp || {
    id: app.id,
    name: app.name,
    icon: app.icon_url ? { light: app.icon_url, dark: app.icon_url } : undefined,
  };
  const usageHref = `${paths.dashboard.gateway.connectors}?hub=calls&sub=analytics&connector_id=${encodeURIComponent(app.id)}`;
  const badgeBg =
    badge.accent === "primary"
      ? alpha(theme.palette.primary.main, isDark ? 0.18 : 0.1)
      : badge.accent === "info"
        ? alpha(theme.palette.info.main, isDark ? 0.18 : 0.1)
        : "status.neutral.bg";
  const badgeBorder =
    badge.accent === "primary"
      ? alpha(theme.palette.primary.main, isDark ? 0.45 : 0.3)
      : badge.accent === "info"
        ? alpha(theme.palette.info.main, isDark ? 0.45 : 0.3)
        : "status.neutral.border";
  const badgeColor =
    badge.accent === "primary"
      ? "primary.main"
      : badge.accent === "info"
        ? "info.main"
        : "status.neutral.fg";

  return (
    <Box
      component="header"
      data-testid="managed-mcp-header"
      sx={{
        p: 2.25,
        borderRadius: 1.5,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: isDark
          ? alpha(theme.palette.primary.main, 0.06)
          : alpha(theme.palette.primary.main, 0.025),
        display: "flex",
        flexDirection: { xs: "column", md: "row" },
        alignItems: { xs: "flex-start", md: "center" },
        justifyContent: "space-between",
        gap: 2,
        minWidth: 0,
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "flex-start",
          gap: 1.75,
          minWidth: 0,
          flex: 1,
        }}
      >
        {/* Dual Future AGI x App brand lockup */}
        <Box
          sx={{
            position: "relative",
            display: "inline-flex",
            alignItems: "center",
            flexShrink: 0,
            pt: 0.25,
          }}
        >
          <AppLogo app={logoApp} size={48} />
          <Box
            sx={{
              position: "absolute",
              right: -6,
              bottom: -6,
              borderRadius: 1,
              bgcolor: "background.paper",
              p: 0.25,
              border: "1px solid",
              borderColor: "divider",
              display: "inline-flex",
            }}
          >
            <FutureAgiMark size={20} />
          </Box>
        </Box>

        <Box sx={{ display: "flex", flexDirection: "column", gap: 0.75, minWidth: 0 }}>
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              flexWrap: "wrap",
              gap: 1,
            }}
          >
            <Typography
              component="h1"
              typography="m2"
              fontWeight="fontWeightSemiBold"
              color="text.primary"
              data-testid="managed-mcp-title"
            >
              {`${app.name} MCP`}
            </Typography>

            <Box
              component="span"
              data-testid="managed-mcp-posture-badge"
              sx={{
                display: "inline-flex",
                alignItems: "center",
                gap: 0.5,
                px: 1.1,
                py: 0.25,
                borderRadius: "9999px",
                border: "1px solid",
                borderColor: badgeBorder,
                bgcolor: badgeBg,
                color: badgeColor,
                typography: "s3",
                fontWeight: "fontWeightMedium",
                whiteSpace: "nowrap",
              }}
            >
              <Iconify icon={badge.icon} width={13} />
              <span>{badge.label}</span>
            </Box>

            <Box data-testid="managed-mcp-connection-status">
              <GatewayStatusChip tone={status.tone} label={status.label} />
            </Box>
          </Box>

          <Typography typography="s2" color="text.secondary">
            {[
              app.vendor && app.vendor !== app.name ? app.vendor : null,
              app.description || badge.detail,
              toolsCount > 0
                ? `${toolsCount} ${toolsCount === 1 ? "tool" : "tools"}`
                : null,
            ]
              .filter(Boolean)
              .join(" · ")}
          </Typography>
        </Box>
      </Box>

      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          flexWrap: "wrap",
          gap: 1,
          flexShrink: 0,
        }}
      >
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          component={RouterLink}
          href={usageHref}
          data-testid="managed-mcp-usage-btn"
          startIcon={<Iconify icon="solar:chart-2-linear" width={14} />}
        >
          Usage &amp; logs
        </Button>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          component={RouterLink}
          href={paths.dashboard.gateway.connectors}
          data-testid="managed-mcp-all-connectors-btn"
        >
          All connectors
        </Button>
      </Box>
    </Box>
  );
}

ManagedMcpHeader.propTypes = {
  app: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string.isRequired,
    vendor: PropTypes.string,
    icon_url: PropTypes.string,
    description: PropTypes.string,
  }).isRequired,
  catalogApp: PropTypes.object,
  posture: PropTypes.string,
  connectionState: PropTypes.string,
  gatewaySynced: PropTypes.bool,
  toolsCount: PropTypes.number,
};
