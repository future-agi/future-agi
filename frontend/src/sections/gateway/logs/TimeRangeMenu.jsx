import React, { useState } from "react";
import PropTypes from "prop-types";
import Button from "@mui/material/Button";
import Divider from "@mui/material/Divider";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";

import { GatewayIcon } from "../shell/gateway-icons";
import { REQUEST_TIME_WINDOWS, timeRangeLabel } from "./explorerFilters";

/**
 * The time range as one button and its menu, in place of a second row of
 * segments beside the quick filters: the Last … windows, then Custom range.
 */
export default function TimeRangeMenu({
  timeWindow,
  startedAfter,
  startedBefore,
  onWindow,
  onCustom,
  sx,
}) {
  const [anchor, setAnchor] = useState(null);
  const label = timeRangeLabel({ timeWindow, startedAfter, startedBefore });
  const custom = timeWindow == null && Boolean(startedAfter || startedBefore);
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
        {REQUEST_TIME_WINDOWS.map(({ label: name, minutes }) => (
          <MenuItem
            key={minutes}
            role="menuitemradio"
            aria-checked={timeWindow === minutes}
            selected={timeWindow === minutes}
            onClick={() => {
              setAnchor(null);
              onWindow(minutes);
            }}
          >
            {name}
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

TimeRangeMenu.propTypes = {
  timeWindow: PropTypes.number,
  startedAfter: PropTypes.string,
  startedBefore: PropTypes.string,
  onWindow: PropTypes.func.isRequired,
  onCustom: PropTypes.func.isRequired,
  sx: PropTypes.object,
};
