import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";
import { alpha } from "@mui/material/styles";

import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";

import { GatewayIcon } from "../shell/gateway-icons";

const gw = paths.dashboard.gateway;

// Formats the Connectors tile caption strictly from live served catalog stats;
// never falls back to hardcoded marketing numbers or false "verified" claims.
export function formatConnectorsQuickCaption(summary) {
  if (!summary || typeof summary.total !== "number" || summary.total <= 0) {
    return "SaaS apps & MCP servers";
  }
  const parts = [];
  if (typeof summary.verified === "number" && summary.verified > 0) {
    parts.push(`${summary.verified.toLocaleString("en-US")} verified`);
  }
  if (
    typeof summary.connectable === "number" &&
    summary.connectable >= 0 &&
    summary.connectable < summary.total
  ) {
    parts.push(
      `${summary.connectable.toLocaleString("en-US")} ready of ${summary.total.toLocaleString("en-US")} listed`,
    );
  } else {
    parts.push(`${summary.total.toLocaleString("en-US")} catalog-listed`);
  }
  if (typeof summary.inlineTools === "number" && summary.inlineTools > 0) {
    parts.push(
      `${summary.inlineTools.toLocaleString("en-US")} catalog tools`,
    );
  }
  return parts.join(" · ");
}

export const QUICK_ACCESS = [
  {
    id: "models",
    icon: "catalog",
    title: "Models",
    caption: "Catalog, pricing and routing",
    href: gw.models,
  },
  {
    id: "connectors",
    icon: "integrations",
    title: "Connectors",
    caption: formatConnectorsQuickCaption(null),
    href: gw.integrations,
  },
  {
    id: "providers",
    icon: "providers",
    title: "Providers",
    caption: "Your provider accounts",
    href: gw.providers,
  },
  {
    id: "keys",
    icon: "keys",
    title: "Gateway keys",
    caption: "API keys for your apps",
    href: gw.keys,
  },
];

// A quiet row of the AI Gateway's main destinations under the Overview
// header: four equal hairline tiles, an icon, a title and one line.
export default function GatewayQuickAccess({ connectorSummary = null }) {
  const items = QUICK_ACCESS.map((item) =>
    item.id === "connectors"
      ? { ...item, caption: formatConnectorsQuickCaption(connectorSummary) }
      : item,
  );
  return (
    <Box
      component="nav"
      aria-label="AI Gateway quick access"
      data-testid="gateway-quick-access"
      sx={{
        display: "grid",
        gridTemplateColumns: {
          xs: "repeat(2, minmax(0, 1fr))",
          md: "repeat(4, minmax(0, 1fr))",
        },
        gap: 1,
      }}
    >
      {items.map((item) => (
        <Box
          key={item.id}
          component={RouterLink}
          href={item.href}
          data-testid={`quick-access-${item.id}`}
          sx={(theme) => ({
            display: "flex",
            alignItems: "center",
            gap: 1.25,
            minWidth: 0,
            px: 1.5,
            py: 1.25,
            borderRadius: 1.5,
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
            color: "text.primary",
            textDecoration: "none",
            transition: "border-color 140ms ease, background-color 140ms ease",
            "&:hover": {
              borderColor: "border.strong",
              bgcolor: alpha(theme.palette.text.primary, 0.03),
            },
            "&:hover [data-quick-arrow]": { color: "text.primary" },
            "&:focus-visible": {
              outline: "2px solid",
              outlineColor: "border.focus",
              outlineOffset: 2,
            },
          })}
        >
          <Box
            aria-hidden
            sx={(theme) => ({
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              flexShrink: 0,
              width: 32,
              height: 32,
              borderRadius: 1,
              bgcolor: alpha(theme.palette.text.primary, 0.06),
              color: "text.primary",
            })}
          >
            <GatewayIcon name={item.icon} size={16} />
          </Box>
          <Box sx={{ minWidth: 0, flex: 1 }}>
            <Typography typography="s1" fontWeight={600} noWrap>
              {item.title}
            </Typography>
            <Typography
              typography="s3"
              color="text.secondary"
              noWrap
              sx={{ fontVariantNumeric: "tabular-nums" }}
            >
              {item.caption}
            </Typography>
          </Box>
          <Box
            data-quick-arrow
            aria-hidden
            sx={{ display: "flex", color: "text.disabled", flexShrink: 0 }}
          >
            <GatewayIcon name="arrowRight" size={14} />
          </Box>
        </Box>
      ))}
    </Box>
  );
}

GatewayQuickAccess.propTypes = {
  connectorSummary: PropTypes.shape({
    total: PropTypes.number,
    connectable: PropTypes.number,
    verified: PropTypes.number,
    inlineTools: PropTypes.number,
  }),
};
