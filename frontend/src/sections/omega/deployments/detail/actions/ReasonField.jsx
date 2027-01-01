import React from "react";
import PropTypes from "prop-types";
import TextField from "@mui/material/TextField";

import { REASON_MAX } from "./actionCopy";

export default function ReasonField({ value, onChange, disabled }) {
  return (
    <TextField
      label="Reason (optional)"
      multiline
      minRows={2}
      fullWidth
      size="small"
      disabled={disabled}
      value={value}
      onChange={(e) => onChange(e.target.value.slice(0, REASON_MAX))}
      inputProps={{ maxLength: REASON_MAX }}
      helperText={
        <>
          Everybody with access can read it in the history.{" "}
          <span data-testid="reason-counter">{`${value.length}/${REASON_MAX}`}</span>
        </>
      }
    />
  );
}

ReasonField.propTypes = {
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
};
