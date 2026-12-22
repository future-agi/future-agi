import React from "react";
import PropTypes from "prop-types";
import { Button, IconButton, Tooltip } from "@mui/material";
import { copyText } from "../models/copyText";
import { GatewayIcon } from "../shell/gateway-icons";

/**
 * "Copy run reference": an id is not content (1122 ruling, A6), so it sits
 * behind this button. Inside a clickable row or card it copies without
 * opening the row. `compact` (a dense grid cell) shows a copy icon with the
 * same name as its label and tooltip.
 */
export default function CopyReference({ value, noun, compact }) {
  const label = `Copy ${noun} reference`;
  const onClick = (event) => {
    event.stopPropagation();
    copyText(value, "Reference copied");
  };
  if (compact) {
    return (
      <Tooltip title={label}>
        <IconButton size="small" aria-label={label} onClick={onClick}>
          <GatewayIcon name="copy" size={14} />
        </IconButton>
      </Tooltip>
    );
  }
  return (
    <Button size="small" variant="outlined" onClick={onClick}>
      {label}
    </Button>
  );
}

CopyReference.propTypes = {
  value: PropTypes.string.isRequired,
  noun: PropTypes.string.isRequired,
  compact: PropTypes.bool,
};
