import React from "react";
import PropTypes from "prop-types";
import { TextField } from "@mui/material";

export const validMatchPattern = (value) =>
  value.length <= 200 && !/[\s?[\]]/.test(value);
export const validMatchPriority = (value) =>
  String(value).trim() !== "" &&
  Number.isInteger(Number(value)) &&
  Number(value) >= -2147483648 &&
  Number(value) <= 2147483647;

export default function CustomModelPatternFields({
  pattern,
  priority,
  onPatternChange,
  onPriorityChange,
  disabled = false,
}) {
  return (
    <>
      <TextField
        label="Also price models matching"
        size="small"
        fullWidth
        value={pattern}
        disabled={disabled}
        onChange={(event) => onPatternChange(event.target.value)}
        inputProps={{ maxLength: 200 }}
        error={!validMatchPattern(pattern)}
        helperText={
          validMatchPattern(pattern)
            ? "Optional. Use * for any characters, e.g. acme-* or org/*/v*. Exact model names always win."
            : "Use up to 200 characters, with * as the only wildcard; no spaces, ? or brackets."
        }
      />
      <TextField
        label="Match priority"
        type="number"
        size="small"
        fullWidth
        value={priority}
        disabled={disabled}
        onChange={(event) => onPriorityChange(event.target.value)}
        inputProps={{ min: -2147483648, max: 2147483647, step: 1 }}
        error={!validMatchPriority(priority)}
        helperText="Higher numbers win. Ties use the longest literal prefix, then the oldest rule."
      />
    </>
  );
}

CustomModelPatternFields.propTypes = {
  pattern: PropTypes.string.isRequired,
  priority: PropTypes.oneOfType([PropTypes.string, PropTypes.number])
    .isRequired,
  onPatternChange: PropTypes.func.isRequired,
  onPriorityChange: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
};
