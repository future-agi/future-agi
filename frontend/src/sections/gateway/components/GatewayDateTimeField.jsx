import React, { useEffect, useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import { AdapterDateFns } from "@mui/x-date-pickers/AdapterDateFns";
import { LocalizationProvider } from "@mui/x-date-pickers/LocalizationProvider";
import { DesktopDateTimePicker } from "@mui/x-date-pickers/DesktopDateTimePicker";
import { renderTimeViewClock } from "@mui/x-date-pickers/timeViewRenderers";
import {
  DATE_TIME_FORMAT,
  dateToWallTime,
  parseTypedDateTime,
  validDate,
  wallTimeToDate,
} from "./gatewayDateTime";

// The gateway's date and time field (A4): a styled picker, not the browser's
// datetime input. 28 px high like the gateway's other fields, a 1 px
// border.default border, radius 6, the label above and the error under the
// field. It reads the way event times read in the
// tables ("Nov 24, 2026 03:50 PM").
//
// The value is a local wall time, "2026-11-24T15:50" (the old datetime-local
// shape), or "" for none, so callers keep their URL and API conversions.
// onChange(next, { invalid }) gets "" while the typed text is not a whole
// date and time yet, with invalid: true.

const FIELD_SX = {
  "& .MuiInputBase-root": {
    height: 28,
    borderRadius: "6px",
    fontSize: 12,
    pr: 0.5,
  },
  "& .MuiInputBase-input": { py: 0, px: 1.25, height: 28 },
  "& .MuiOutlinedInput-notchedOutline": {
    borderColor: "border.default",
    borderWidth: "1px",
  },
  "& .MuiInputBase-root.Mui-focused .MuiOutlinedInput-notchedOutline": {
    borderWidth: "1px",
  },
  // The calendar button sits inside the field: 24 px, no edge="end"
  // negative margin pushing it over the border, a muted 16 px icon.
  "& .MuiInputAdornment-root": { ml: 0.5, mr: 0.25, height: 24 },
  "& .MuiInputAdornment-root .MuiIconButton-root": {
    p: 0.5,
    m: 0,
    width: 24,
    height: 24,
    borderRadius: "4px",
    color: "text.disabled",
    "&:hover": { color: "text.secondary" },
  },
  "& .MuiFormHelperText-root": { mx: 0, mt: 0.5, fontSize: 11 },
};

// An outline calendar drawn at 16 px in the text's muted colour. The theme's
// picker default is a 24 px duotone glyph, which reads as a dark blob in a
// 28 px field.
function CalendarIcon() {
  return (
    <svg
      width="16"
      height="16"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      <rect width="18" height="18" x="3" y="4" rx="2" />
      <path d="M16 2v4" />
      <path d="M8 2v4" />
      <path d="M3 10h18" />
    </svg>
  );
}

// Narrow screens pick the date, then the time, so the picker fits 390 px.
const NARROW_VIEW_RENDERERS = {
  hours: renderTimeViewClock,
  minutes: renderTimeViewClock,
};

// Read when the field renders: the picker opens on demand, so it does not
// need to follow a resize while closed.
function isNarrowScreen() {
  if (typeof window === "undefined" || !window.matchMedia) return false;
  return Boolean(window.matchMedia("(max-width:599.95px)")?.matches);
}

export default function GatewayDateTimeField({
  label,
  value,
  onChange,
  error = false,
  helperText,
  id,
  disabled = false,
}) {
  const autoId = useId();
  const inputId = id || `gateway-date-time-${autoId}`;
  const narrow = isNarrowScreen();

  const [date, setDate] = useState(() => wallTimeToDate(value));
  // The last value this field reported: a parent echoing it back must not
  // wipe half-typed text.
  const reported = useRef(value || "");

  useEffect(() => {
    if ((value || "") === reported.current) return;
    reported.current = value || "";
    setDate(wallTimeToDate(value));
  }, [value]);

  const handleChange = (next) => {
    setDate(next);
    const invalid = next !== null && !validDate(next);
    const wall = invalid ? "" : dateToWallTime(next);
    reported.current = wall;
    onChange(wall, { invalid });
  };

  // A whole date pasted as one string ("11/20/2026 10:00 AM") is read here:
  // the sectioned field would only take it in its own format and otherwise
  // drop it without a word. Text it cannot read reports invalid, so the
  // caller shows its error.
  const handlePasteCapture = (event) => {
    if (event.target?.id !== inputId) return;
    const text = event.clipboardData?.getData("text") ?? "";
    if (!/[\s/:,-]/.test(text.trim())) return;
    event.preventDefault();
    event.stopPropagation();
    handleChange(parseTypedDateTime(text) ?? new Date(Number.NaN));
  };

  return (
    <Box onPasteCapture={handlePasteCapture}>
      <Typography
        component="label"
        htmlFor={inputId}
        variant="body2"
        sx={{
          display: "block",
          mb: 0.5,
          fontSize: 12,
          fontWeight: 500,
          color: "text.primary",
        }}
      >
        {label}
      </Typography>
      <LocalizationProvider dateAdapter={AdapterDateFns}>
        <DesktopDateTimePicker
          value={date}
          onChange={handleChange}
          format={DATE_TIME_FORMAT}
          disabled={disabled}
          viewRenderers={narrow ? NARROW_VIEW_RENDERERS : undefined}
          slots={{ openPickerIcon: CalendarIcon }}
          slotProps={{
            textField: {
              id: inputId,
              size: "small",
              fullWidth: true,
              error,
              helperText,
              sx: FIELD_SX,
            },
            openPickerButton: {
              "aria-label": `Choose ${label.toLowerCase()}`,
              edge: false,
              size: "small",
            },
          }}
        />
      </LocalizationProvider>
    </Box>
  );
}

GatewayDateTimeField.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string,
  onChange: PropTypes.func.isRequired,
  error: PropTypes.bool,
  helperText: PropTypes.node,
  id: PropTypes.string,
  disabled: PropTypes.bool,
};
