import React, { useState } from "react";
import PropTypes from "prop-types";
import Button from "@mui/material/Button";
import Divider from "@mui/material/Divider";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";
import Typography from "@mui/material/Typography";

import { GatewayIcon } from "../shell/gateway-icons";

/**
 * A time range as one outlined button naming the range, and its menu: the
 * preset windows, then Custom range. Request Logs and Analytics share it.
 */
export default function RangeMenu({
  label,
  options,
  value,
  custom = false,
  onSelect,
  onCustom,
  note,
  sx,
}) {
  const [anchor, setAnchor] = useState(null);
  return (
    <>
      <Button
        variant="outlined"
        aria-label={`Time range: ${label}`}
        aria-haspopup="menu"
        aria-expanded={Boolean(anchor)}
        startIcon={<GatewayIcon name="clock" size={16} />}
        endIcon={<GatewayIcon name="chevronDown" size={14} />}
        onClick={(event) => setAnchor(event.currentTarget)}
        sx={{ whiteSpace: "nowrap", flexShrink: 0, height: 32, ...sx }}
      >
        {label}
      </Button>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        MenuListProps={{ dense: true, "aria-label": "Time range" }}
      >
        {note && (
          <Typography
            component="li"
            role="presentation"
            typography="s2"
            color="text.tertiary"
            sx={{ px: 2, py: 0.75, display: "block" }}
          >
            {note}
          </Typography>
        )}
        {options.map((option) => (
          <MenuItem
            key={option.value}
            role="menuitemradio"
            aria-checked={!custom && value === option.value}
            selected={!custom && value === option.value}
            onClick={() => {
              setAnchor(null);
              onSelect(option.value);
            }}
          >
            {option.label}
          </MenuItem>
        ))}
        <Divider />
        <MenuItem
          role="menuitemradio"
          aria-checked={custom}
          selected={custom}
          onClick={() => {
            setAnchor(null);
            onCustom();
          }}
        >
          Custom range…
        </MenuItem>
      </Menu>
    </>
  );
}

RangeMenu.propTypes = {
  label: PropTypes.string.isRequired,
  options: PropTypes.arrayOf(
    PropTypes.shape({
      value: PropTypes.oneOfType([PropTypes.string, PropTypes.number])
        .isRequired,
      label: PropTypes.string.isRequired,
    }),
  ).isRequired,
  value: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  custom: PropTypes.bool,
  onSelect: PropTypes.func.isRequired,
  onCustom: PropTypes.func.isRequired,
  note: PropTypes.node,
  sx: PropTypes.object,
};
