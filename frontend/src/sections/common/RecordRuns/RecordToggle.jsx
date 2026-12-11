import React, { useId } from "react";
import PropTypes from "prop-types";
import { Box, FormControlLabel, Switch, Typography } from "@mui/material";
import { RECORD_HELP, RECORD_LABEL } from "./recordModel";

/** Choose whether the new runs appear on the leaderboard. */
export default function RecordToggle({ checked = true, onChange }) {
  const helpId = useId();
  return (
    <Box data-testid="review-record" sx={{ maxWidth: 320 }}>
      <FormControlLabel
        sx={{ ml: 0, gap: 0.75 }}
        control={
          <Switch
            size="small"
            checked={checked}
            onChange={(event) => onChange(event.target.checked)}
            inputProps={{
              "aria-describedby": helpId,
              "data-testid": "review-record-switch",
            }}
          />
        }
        label={
          <Typography typography="s2" color="text.primary">
            {RECORD_LABEL}
          </Typography>
        }
      />
      <Typography
        id={helpId}
        typography="s3"
        color="text.secondary"
        sx={{ mt: 0.5 }}
      >
        {RECORD_HELP}
      </Typography>
    </Box>
  );
}

RecordToggle.propTypes = {
  checked: PropTypes.bool,
  onChange: PropTypes.func.isRequired,
};
