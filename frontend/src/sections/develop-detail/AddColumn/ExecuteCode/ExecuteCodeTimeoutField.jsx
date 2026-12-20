import React from "react";
import PropTypes from "prop-types";
import { TextField } from "@mui/material";
import { clampTimeoutSeconds, EXECUTE_CODE_TIMEOUT } from "./executeCodeModel";

/** Time limit per cell, in seconds. Shown in the add and edit code form. */
const ExecuteCodeTimeoutField = ({ value, onChange }) => (
  <TextField
    label="Time limit per cell (seconds)"
    size="small"
    type="number"
    value={value ?? EXECUTE_CODE_TIMEOUT.default}
    onChange={(e) => onChange?.(e.target.value)}
    onBlur={() => onChange?.(clampTimeoutSeconds(value))}
    inputProps={{
      min: EXECUTE_CODE_TIMEOUT.min,
      max: EXECUTE_CODE_TIMEOUT.max,
    }}
    helperText={`Whole seconds, ${EXECUTE_CODE_TIMEOUT.min} to ${EXECUTE_CODE_TIMEOUT.max}. A cell that runs longer shows an error.`}
  />
);

ExecuteCodeTimeoutField.propTypes = {
  value: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  onChange: PropTypes.func,
};

export default ExecuteCodeTimeoutField;
