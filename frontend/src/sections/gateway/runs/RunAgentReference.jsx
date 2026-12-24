import React from "react";
import PropTypes from "prop-types";
import { Button, IconButton, Tooltip } from "@mui/material";
import { CARD_QUERY } from "../components/useCardLayout";
import { copyText } from "../models/copyText";
import { GatewayIcon } from "../shell/gateway-icons";

const LABEL = "Copy agent reference";

export default function RunAgentReference({ value, compact }) {
  const copy = (event) => {
    event.stopPropagation();
    copyText(value, "Reference copied");
  };

  if (compact) {
    return (
      <Tooltip title={LABEL} disableInteractive>
        <IconButton
          size="small"
          aria-label={LABEL}
          onClick={copy}
          sx={{ flexShrink: 0 }}
        >
          <GatewayIcon name="copy" size={14} />
        </IconButton>
      </Tooltip>
    );
  }

  return (
    <Button
      size="small"
      variant="outlined"
      onClick={copy}
      sx={{ [`@media ${CARD_QUERY}`]: { minHeight: 44 } }}
    >
      {LABEL}
    </Button>
  );
}

RunAgentReference.propTypes = {
  value: PropTypes.string.isRequired,
  compact: PropTypes.bool,
};
