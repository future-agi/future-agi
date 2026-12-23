import React, { useId } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Checkbox from "@mui/material/Checkbox";
import FormControlLabel from "@mui/material/FormControlLabel";
import Typography from "@mui/material/Typography";

/**
 * The choice to keep answering calls during a switch, with what it costs. The
 * second copy ends with the switch only where the agent is limited to one copy.
 * Otherwise it is an ordinary copy from then on, and when that stops is up to
 * the server's scaling: the text promises no time.
 */
export default function KeepTrafficChoice({
  deployment,
  checked,
  disabled,
  onChange,
}) {
  const helpId = useId();
  const max = deployment.scale?.max;
  return (
    <Box data-testid="keep-traffic">
      <FormControlLabel
        disabled={disabled}
        control={
          <Checkbox
            size="small"
            checked={checked}
            onChange={(event) => onChange(event.target.checked)}
            inputProps={{ "aria-describedby": helpId }}
          />
        }
        label={
          <Typography typography="s1">
            Keep answering calls during the switch
          </Typography>
        }
        sx={{ mr: 0 }}
      />
      <Typography
        id={helpId}
        typography="s2"
        color="text.secondary"
        sx={{ pl: 3.5 }}
      >
        A second copy of the agent starts first, so the switch takes longer.{" "}
        {max === 1
          ? "It stops right after the switch."
          : "It can stay on for some time after the switch."}{" "}
        A run that is open now may still have to wait.
      </Typography>
    </Box>
  );
}

KeepTrafficChoice.propTypes = {
  deployment: PropTypes.object.isRequired,
  checked: PropTypes.bool.isRequired,
  disabled: PropTypes.bool,
  onChange: PropTypes.func.isRequired,
};
