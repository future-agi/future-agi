import React from "react";
import PropTypes from "prop-types";
import ToggleButton from "@mui/material/ToggleButton";
import ToggleButtonGroup from "@mui/material/ToggleButtonGroup";

import { SEGMENT_SX } from "./segmentStyle";
import { useToggleGroupKeyboardNav } from "../components/useToggleGroupKeyboardNav";

// The gateway's one time-range control (Analytics, Guardrails analytics): a
// value switch, so a toggle group, never a second strip of tabs.
export default function RangeToggle({ value, options, onChange }) {
  const { getItemProps } = useToggleGroupKeyboardNav({
    values: options.map((opt) => opt.value),
    value,
    onSelect: onChange,
  });
  return (
    <ToggleButtonGroup
      value={value}
      exclusive
      size="small"
      aria-label="Time range"
      onChange={(_event, next) => next && onChange(next)}
      sx={{
        alignSelf: "flex-start",
        ...SEGMENT_SX,
      }}
    >
      {options.map((option, index) => (
        <ToggleButton
          key={option.value}
          value={option.value}
          {...getItemProps(option.value, index)}
        >
          {option.label}
        </ToggleButton>
      ))}
    </ToggleButtonGroup>
  );
}

RangeToggle.propTypes = {
  value: PropTypes.string.isRequired,
  options: PropTypes.arrayOf(
    PropTypes.shape({
      value: PropTypes.string.isRequired,
      label: PropTypes.string.isRequired,
    }),
  ).isRequired,
  onChange: PropTypes.func.isRequired,
};
