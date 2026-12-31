import PropTypes from "prop-types";
import { Box, Tooltip, Typography } from "@mui/material";
import StatusBadge from "src/components/status-badge";
import { isKeyExpired } from "../view/keyExpiry";
import { KEY_STATUSES, keyStatus } from "./keyFilters";
import { expiryText } from "./keyText";

const row = PropTypes.object.isRequired;

export function KeyStatusBadge({ row: key }) {
  const status = KEY_STATUSES.find(({ value }) => value === keyStatus(key));
  return <StatusBadge label={status.label} role={status.role} size="sm" />;
}
KeyStatusBadge.propTypes = { row };

export function MaskedKey({ value }) {
  return (
    <Tooltip
      describeChild
      title="Keys can only be copied when created. Create a new key if you lost this one."
    >
      <Typography
        variant="s1"
        noWrap
        tabIndex={0}
        sx={{
          display: "block",
          width: "fit-content",
          maxWidth: 1,
          fontFamily: "monospace",
          color: "text.tertiary",
        }}
      >
        {value}
      </Typography>
    </Tooltip>
  );
}
MaskedKey.propTypes = { value: PropTypes.string };

export function TwoLines({ title, children, strong }) {
  return (
    <Box sx={{ minWidth: 0 }}>
      <Typography
        variant="s1"
        noWrap
        title={title}
        sx={{
          display: "block",
          fontWeight: strong ? 500 : 400,
          color: strong ? "text.primary" : "text.secondary",
        }}
      >
        {title}
      </Typography>
      {children}
    </Box>
  );
}
TwoLines.propTypes = {
  title: PropTypes.string,
  children: PropTypes.node,
  strong: PropTypes.bool,
};

export function CellText({ children, muted }) {
  return (
    <Typography
      variant="s1"
      noWrap
      title={children}
      sx={{ color: muted ? "text.tertiary" : "text.secondary" }}
    >
      {children}
    </Typography>
  );
}
CellText.propTypes = { children: PropTypes.string, muted: PropTypes.bool };

export function ExpiryCell({ row: key }) {
  return (
    <CellText muted={!key.expires_at || isKeyExpired(key)}>
      {expiryText(key)}
    </CellText>
  );
}
ExpiryCell.propTypes = { row };
