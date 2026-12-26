import React from "react";
import PropTypes from "prop-types";
import ToggleButton from "@mui/material/ToggleButton";
import ToggleButtonGroup from "@mui/material/ToggleButtonGroup";
import Select from "@mui/material/Select";
import MenuItem from "@mui/material/MenuItem";

import { useResponsive } from "src/hooks/use-responsive";

import { GatewayIcon } from "../shell/gateway-icons";
import { useToggleGroupKeyboardNav } from "./useToggleGroupKeyboardNav";

// The gateway's one-of-many list filter (Keys status, Logs status): a
// segmented control, 32px tall with a 6px radius, never a strip of ~22px
// pills. View switches stay underline tabs.
//
// Below the sm breakpoint a control with more than PHONE_SELECT_ABOVE options
// would run past the screen (a strip of five toggles is wider than 390 px),
// so it becomes a compact select with the same label and the same onChange.
const PHONE_SELECT_ABOVE = 3;

// The select's styled chevron (no native OS arrow). MUI hands the icon its
// className, which positions it and turns it when the menu is open.
function ChevronIcon({ className }) {
  return <GatewayIcon name="chevronDown" size={16} className={className} />;
}

ChevronIcon.propTypes = { className: PropTypes.string };

export default function SegmentedFilter({
  options,
  value,
  onChange,
  "aria-label": ariaLabel,
  sx,
}) {
  const phone = useResponsive("down", "sm");
  const { getItemProps } = useToggleGroupKeyboardNav({
    values: options.map((opt) => opt.value),
    value,
    onSelect: onChange,
    disabledValues: new Set(
      options.filter((opt) => opt.disabled).map((opt) => opt.value),
    ),
  });
  if (phone && options.length > PHONE_SELECT_ABOVE) {
    const selected = options.find((option) => option.value === value);
    return (
      <Select
        size="small"
        displayEmpty
        value={selected ? selected.value : ""}
        onChange={(event) => onChange(event.target.value)}
        IconComponent={ChevronIcon}
        SelectDisplayProps={{ "aria-label": ariaLabel }}
        renderValue={(next) =>
          selected && next === selected.value ? selected.label : ariaLabel
        }
        sx={{
          alignSelf: "center",
          height: 32,
          minWidth: 0,
          maxWidth: "100%",
          borderRadius: "6px",
          typography: "s2",
          "& .MuiOutlinedInput-notchedOutline": {
            borderColor: "border.default",
            borderRadius: "6px",
          },
          "& .MuiSelect-select": {
            display: "flex",
            alignItems: "center",
            height: "100%",
            boxSizing: "border-box",
            py: 0,
            pl: 1.5,
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          },
          "& .MuiSelect-icon": { right: 8 },
          ...sx,
        }}
      >
        {options.map((option) => (
          <MenuItem
            key={String(option.value)}
            value={option.value}
            disabled={option.disabled}
          >
            {option.label}
          </MenuItem>
        ))}
      </Select>
    );
  }
  return (
    <ToggleButtonGroup
      value={value}
      exclusive
      size="small"
      aria-label={ariaLabel}
      // Clicking the chosen segment again would send null; the choice stays.
      onChange={(_event, next) => next !== null && onChange(next)}
      sx={{
        alignSelf: "center",
        minWidth: 0,
        maxWidth: "100%",
        ...sx,
      }}
    >
      {options.map((option, index) => (
        <ToggleButton
          key={String(option.value)}
          value={option.value}
          disabled={option.disabled}
          {...getItemProps(option.value, index)}
        >
          {option.label}
        </ToggleButton>
      ))}
    </ToggleButtonGroup>
  );
}

SegmentedFilter.propTypes = {
  options: PropTypes.arrayOf(
    PropTypes.shape({
      value: PropTypes.string.isRequired,
      label: PropTypes.string.isRequired,
      disabled: PropTypes.bool,
    }),
  ).isRequired,
  value: PropTypes.string,
  onChange: PropTypes.func.isRequired,
  "aria-label": PropTypes.string.isRequired,
  sx: PropTypes.object,
};
