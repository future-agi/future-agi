import { Box, Chip, Typography } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import { fDate } from "src/utils/format-time";
import { isKeyExpired, parseExpiry } from "./keyExpiry";

const chipSx = {
  ml: 1,
  flexShrink: 0,
  height: 22,
  fontSize: 11,
  borderRadius: "4px",
};

const rowPropType = PropTypes.shape({
  enabled: PropTypes.bool,
  expires_at: PropTypes.string,
  is_expired: PropTypes.bool,
});

// Expired wins over Disabled: auth disables a key once it sees it expired,
// and the admin needs to know why it stopped working.
function keyStatusLabel(row) {
  if (isKeyExpired(row)) return "Expired";
  return row.enabled === false ? "Disabled" : "Active";
}

const STATUS_DOT = {
  Active: "success.main",
  Disabled: "text.disabled",
  Expired: "warning.main",
};

export function KeyStatus({ row }) {
  if (!row) return null;
  const label = keyStatusLabel(row);
  return (
    <Box sx={{ display: "flex", alignItems: "center", gap: 0.75, height: 1 }}>
      <Box
        aria-hidden
        sx={{
          width: 8,
          height: 8,
          borderRadius: "50%",
          bgcolor: STATUS_DOT[label],
          flexShrink: 0,
        }}
      />
      <Typography typography="s2" color="text.primary" noWrap>
        {label}
      </Typography>
    </Box>
  );
}

KeyStatus.propTypes = { row: rowPropType };

export const KeyStatusChip = ({ row }) => {
  const label = keyStatusLabel(row);
  if (label === "Disabled") {
    return (
      <Chip
        label={label}
        sx={{ ...chipSx, color: "text.primary", bgcolor: "background.neutral" }}
      />
    );
  }
  return (
    <Chip
      label={label}
      color={label === "Expired" ? "warning" : "success"}
      variant="outlined"
      sx={chipSx}
    />
  );
};

KeyStatusChip.propTypes = { row: rowPropType.isRequired };

const KeyExpiryStatus = ({ row }) => {
  const expiresAt = parseExpiry(row?.expires_at);

  return (
    <Typography
      variant="body2"
      noWrap
      sx={{
        fontSize: 13,
        color: !expiresAt || isKeyExpired(row) ? "text.secondary" : undefined,
      }}
    >
      {expiresAt ? fDate(expiresAt) : "Never"}
    </Typography>
  );
};

KeyExpiryStatus.propTypes = { row: rowPropType };

export default KeyExpiryStatus;
