import React from "react";
import PropTypes from "prop-types";
import {
  Box,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import CustomTooltip from "src/components/tooltip";
import { INBOUND_OUTBOUND_COPY } from "./constants";

const CallDirectionField = ({
  inbound,
  outboundLocked = false,
  onChange,
}) => {
  const mode = inbound ? "inbound" : "outbound";
  const copy = inbound
    ? INBOUND_OUTBOUND_COPY.inbound
    : INBOUND_OUTBOUND_COPY.outbound;
  const tooltipTitle = outboundLocked
    ? "Outbound calls aren't supported for the Others provider. The agent uses your own endpoint, so only inbound is available."
    : copy.tooltip;

  return (
    <Box
      display="flex"
      justifyContent="space-between"
      alignItems="center"
      border="1px solid"
      borderColor="background.neutral"
      borderRadius="8px !important"
      p={1.5}
      zIndex={999}
    >
      <Box display="flex" flexDirection="column">
        <Typography
          typography="s1"
          fontWeight="fontWeightMedium"
          color="text.primary"
        >
          {copy.title}
        </Typography>
        <Typography
          typography="s2_1"
          fontWeight="fontWeightRegular"
          color="text.secondary"
        >
          {copy.description}
        </Typography>
      </Box>
      <CustomTooltip
        show
        title={tooltipTitle}
        placement="bottom"
        arrow
        size="small"
        type="black"
      >
        <Box>
          <ToggleButtonGroup
            value={mode}
            exclusive
            size="small"
            aria-label="Call direction"
            onChange={(_, value) => {
              if (!value) return;
              onChange(value === "inbound");
            }}
          >
            <ToggleButton value="inbound">Inbound</ToggleButton>
            <ToggleButton value="outbound" disabled={outboundLocked}>
              Outbound
            </ToggleButton>
          </ToggleButtonGroup>
        </Box>
      </CustomTooltip>
    </Box>
  );
};

CallDirectionField.propTypes = {
  inbound: PropTypes.bool,
  outboundLocked: PropTypes.bool,
  onChange: PropTypes.func.isRequired,
};

export default CallDirectionField;
