import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import SvgIcon from "@mui/material/SvgIcon";
import Tooltip from "@mui/material/Tooltip";

import { GatewayStatusChip } from "../../components/frame";
import { GatewayIcon } from "../../shell/gateway-icons";
import {
  APP_STATUS,
  COMING_SOON,
  READINESS_LABELS,
  effectiveTier,
  tierBadge,
} from "../catalog-model";

// An app's status on the gateway status chip, the one every gateway page
// uses (Providers, MCP, Keys), so a connected app reads like a healthy
// provider in light and dark.
const STATUS_CHIPS = {
  [APP_STATUS.CONNECTED]: { tone: "healthy", label: "Connected" },
  [APP_STATUS.NEEDS_KEY]: { tone: "warning", label: "Needs key" },
  [APP_STATUS.NOT_CONNECTED]: { tone: "warning", label: "Not connected" },
  [APP_STATUS.OFF]: { tone: "neutral", label: "Turned off" },
  [APP_STATUS.COMING_SOON]: { tone: "neutral", label: COMING_SOON },
};

// An app the catalog holds reads "Coming soon"; its row and drawer say why.
// Without `showIcon` (a narrow row) the chip is its label alone.
export function AppStatusChip({ status, label, showIcon = true }) {
  const text = label ?? READINESS_LABELS[status];
  const chip =
    STATUS_CHIPS[status] || (text && { tone: "neutral", label: text });
  if (!chip) return null;
  return (
    <GatewayStatusChip
      tone={chip.tone}
      label={label ?? chip.label}
      showIcon={showIcon}
    />
  );
}

AppStatusChip.propTypes = {
  status: PropTypes.string,
  label: PropTypes.string,
  showIcon: PropTypes.bool,
};

// The provider's quality tier, the only source of a badge: the gateway's
// outlined chip, with what the tier means in a tooltip on hover or focus.
export function TierBadge({ provider, connected = false }) {
  const badge = tierBadge(provider, { connected });
  if (!badge) return null;
  const tier = effectiveTier(provider);
  let icon;
  if (tier === "listed") {
    icon = (
      <SvgIcon sx={{ fontSize: 12 }}>
        <path d="M11 7h2v2h-2zm0 4h2v6h-2zm1-9a10 10 0 1 0 0 20 10 10 0 0 0 0-20zm0 18a8 8 0 1 1 0-16 8 8 0 0 1 0 16z" />
      </SvgIcon>
    );
  } else if (tier === "verified") {
    icon = (
      <SvgIcon sx={{ fontSize: 12 }}>
        <path d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zm-1.2 14.2-3.5-3.5 1.4-1.4 2.1 2.1 4.9-4.9 1.4 1.4-6.3 6.3z" />
      </SvgIcon>
    );
  } else if (tier === "official") {
    icon = (
      <SvgIcon sx={{ fontSize: 12 }}>
        <path d="M12 2 4 5v6.1c0 5 3.4 9.7 8 10.9 4.6-1.2 8-5.9 8-10.9V5l-8-3zm-1 14-3.5-3.5 1.4-1.4L11 13.2l4.6-4.6 1.4 1.4L11 16z" />
      </SvgIcon>
    );
  } else if (tier === "optimized") {
    icon = (
      <SvgIcon sx={{ fontSize: 12 }}>
        <path d="M13 2 3 14h7l-1 8 10-12h-7l1-8z" />
      </SvgIcon>
    );
  }
  return (
    <Tooltip title={badge.hint} describeChild>
      <Chip
        size="small"
        variant="outlined"
        color={badge.color}
        label={badge.label}
        icon={icon}
        tabIndex={0}
        data-tier-help
        sx={{
          typography: "s3",
          cursor: "help",
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "text.link",
          },
        }}
      />
    </Tooltip>
  );
}

TierBadge.propTypes = {
  provider: PropTypes.object,
  // The app is connected: the hint asks nothing before connecting.
  connected: PropTypes.bool,
};

// A disclosure button that reads as a control: the link colour and a chevron
// that turns with its state, in light and dark.
export function DisclosureButton({ open, controls, onToggle, children }) {
  return (
    <Button
      size="small"
      variant="outlined"
      color="primary"
      aria-expanded={open}
      aria-controls={controls}
      onClick={onToggle}
      endIcon={
        <GatewayIcon name={open ? "chevronUp" : "chevronDown"} size={16} />
      }
      sx={{
        px: 0.5,
        minWidth: 0,
        color: "text.link",
        "&:hover": { textDecoration: "underline", bgcolor: "transparent" },
      }}
    >
      {children}
    </Button>
  );
}

DisclosureButton.propTypes = {
  open: PropTypes.bool.isRequired,
  controls: PropTypes.string,
  onToggle: PropTypes.func.isRequired,
  children: PropTypes.node.isRequired,
};

// Facts an admin may need but a first reading does not: closed behind an
// "Advanced details" disclosure until asked for, and nothing is removed.
export function AdvancedDisclosure({ children }) {
  const id = useId();
  const [open, setOpen] = useState(false);
  return (
    <Box>
      <DisclosureButton
        open={open}
        controls={id}
        onToggle={() => setOpen((value) => !value)}
      >
        Advanced details
      </DisclosureButton>
      {open && <Box id={id}>{children}</Box>}
    </Box>
  );
}

AdvancedDisclosure.propTypes = { children: PropTypes.node };
