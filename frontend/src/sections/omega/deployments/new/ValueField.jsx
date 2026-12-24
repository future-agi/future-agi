import React from "react";
import PropTypes from "prop-types";
import IconButton from "@mui/material/IconButton";
import InputAdornment from "@mui/material/InputAdornment";
import TextField from "@mui/material/TextField";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";

/** A variable's value: dots until the person asks to see it. */
export default function ValueField({
  label,
  subject,
  value,
  onChange,
  visible,
  onToggleVisible,
  problem,
  placeholder = "value",
}) {
  const word = visible ? "Hide" : "Show";
  return (
    <TextField
      size="small"
      type={visible ? "text" : "password"}
      placeholder={placeholder}
      value={value}
      onChange={(e) => onChange(e.target.value)}
      error={Boolean(problem)}
      helperText={problem || " "}
      inputProps={{
        "aria-label": label,
        spellCheck: false,
        autoComplete: "new-password",
      }}
      InputProps={{
        endAdornment: (
          <InputAdornment position="end">
            <Tooltip title={`${word} value`}>
              <IconButton
                edge="end"
                aria-label={`${word} ${subject}`}
                onClick={onToggleVisible}
              >
                <Typography component="span" sx={{ fontSize: 11 }}>
                  {word}
                </Typography>
              </IconButton>
            </Tooltip>
          </InputAdornment>
        ),
      }}
      sx={{ flex: 1, minWidth: 0, "& input": { fontFamily: "monospace" } }}
    />
  );
}

ValueField.propTypes = {
  /** The field's own name, for a screen reader. */
  label: PropTypes.string.isRequired,
  /** What its Show and Hide button names. */
  subject: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  visible: PropTypes.bool.isRequired,
  onToggleVisible: PropTypes.func.isRequired,
  problem: PropTypes.string,
  placeholder: PropTypes.string,
};
