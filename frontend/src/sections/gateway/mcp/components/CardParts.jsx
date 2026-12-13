import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";

// A moment on a stacked card: the caller's own text, in a <time> element
// that carries the full timestamp (decisions: dates).
export function CardTime({ value, text }) {
  const date = value ? new Date(value) : null;
  const valid = date && !Number.isNaN(date.getTime());
  if (!valid) return <>{text}</>;
  return (
    <Box
      component="time"
      dateTime={date.toISOString()}
      title={date.toLocaleString("en-US", {
        dateStyle: "medium",
        timeStyle: "long",
      })}
    >
      {text}
    </Box>
  );
}

CardTime.propTypes = {
  value: PropTypes.string,
  text: PropTypes.node,
};

// The grid sorted by its column headers; the cards have none, so a 32px
// "Sort by" select stands in. `options` are { value, label }.
export function CardSort({ value, onChange, options }) {
  return (
    <TextField
      select
      size="small"
      label="Sort by"
      value={value}
      onChange={(event) => onChange(event.target.value)}
      SelectProps={{ MenuProps: { disableScrollLock: true } }}
      sx={{ "& .MuiInputBase-root": { height: 32, borderRadius: "6px" } }}
    >
      {options.map((option) => (
        <MenuItem key={option.value} value={option.value}>
          {option.label}
        </MenuItem>
      ))}
    </TextField>
  );
}

CardSort.propTypes = {
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  options: PropTypes.arrayOf(
    PropTypes.shape({ value: PropTypes.string, label: PropTypes.string }),
  ).isRequired,
};
