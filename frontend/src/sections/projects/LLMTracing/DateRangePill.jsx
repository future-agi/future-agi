import React, { useRef, useState } from "react";
import PropTypes from "prop-types";
import { Button, MenuItem, Popover, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import CustomDateRangePicker from "src/components/custom-datepicker/DatePicker";
import { observePresetDateFilter } from "../timeWindowPresets";

export const DATE_OPTIONS = [
  { key: "Today", label: "Today" },
  { key: "Yesterday", label: "Yesterday" },
  { key: "7D", label: "Past 7D" },
  { key: "30D", label: "Past 30D" },
  { key: "3M", label: "Past 3M" },
  { key: "6M", label: "Past 6M" },
  { key: "12M", label: "Past 12M" },
  { key: "Custom", label: "Custom range" },
];

export const DATE_OPTION_LABELS = DATE_OPTIONS.reduce((acc, o) => {
  acc[o.key] = o.label;
  return acc;
}, {});

const DEFAULT_PILL_SX = {
  textTransform: "none",
  fontWeight: 500,
  fontSize: 12,
  height: 32,
  borderColor: "divider",
  color: "text.primary",
  "&:hover": { borderColor: "text.secondary" },
};

// Delegates to the shared Observe preset window (hour-floored start,
// next-midnight end) so every picker and the default load agree.
export function dateFilterForOption(option) {
  return observePresetDateFilter(option);
}

const DateRangePill = ({
  dateFilter,
  setDateFilter,
  label,
  sx,
  optionCounts,
  onMenuChange,
}) => {
  const [dateAnchor, setDateAnchor] = useState(null);
  const [customDateOpen, setCustomDateOpen] = useState(false);
  const dateButtonRef = useRef(null);
  const closeMenu = () => {
    setDateAnchor(null);
    onMenuChange?.(false);
  };

  const displayLabel =
    label ||
    (dateFilter?.dateOption
      ? DATE_OPTION_LABELS[dateFilter.dateOption] || "Custom"
      : "Past 7D");

  const handleDateOptionChange = (option) => {
    closeMenu();
    if (!setDateFilter) return;
    if (option === "Custom") {
      setCustomDateOpen(true);
      return;
    }
    const filter = dateFilterForOption(option);
    if (filter) {
      setDateFilter((prev) => ({
        ...prev,
        dateFilter: filter,
        dateOption: option,
      }));
    }
  };

  return (
    <>
      <Button
        ref={dateButtonRef}
        variant="outlined"
        size="small"
        startIcon={<Iconify icon="solar:calendar-linear" width={16} />}
        endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={14} />}
        onClick={(e) => {
          setDateAnchor(e.currentTarget);
          onMenuChange?.(true);
        }}
        sx={{ ...DEFAULT_PILL_SX, ...sx }}
      >
        {displayLabel}
      </Button>
      <Popover
        open={Boolean(dateAnchor)}
        anchorEl={dateAnchor}
        onClose={closeMenu}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        slotProps={{
          paper: { sx: { mt: 0.5, borderRadius: "8px", minWidth: 200 } },
        }}
      >
        {DATE_OPTIONS.map((opt) => (
          <MenuItem
            key={opt.key}
            selected={dateFilter?.dateOption === opt.key}
            onClick={() => handleDateOptionChange(opt.key)}
            // Read as "Past 30D, 900", not run together.
            aria-label={
              optionCounts?.[opt.key] != null
                ? `${opt.label}, ${optionCounts[opt.key]}`
                : undefined
            }
            sx={{ py: 0.75 }}
          >
            {opt.label}
            {optionCounts?.[opt.key] != null && (
              <Typography
                component="span"
                variant="s3"
                color="text.secondary"
                sx={{ ml: "auto", pl: 2, fontVariantNumeric: "tabular-nums" }}
              >
                {optionCounts[opt.key]}
              </Typography>
            )}
          </MenuItem>
        ))}
      </Popover>
      <CustomDateRangePicker
        open={customDateOpen}
        onClose={() => setCustomDateOpen(false)}
        anchorEl={dateButtonRef.current}
        value={dateFilter?.dateFilter}
        setDateFilter={(range) => {
          setDateFilter?.((prev) => ({
            ...prev,
            dateFilter: range,
            dateOption: "Custom",
          }));
          setCustomDateOpen(false);
        }}
        setDateOption={() => {}}
      />
    </>
  );
};

DateRangePill.propTypes = {
  dateFilter: PropTypes.object,
  setDateFilter: PropTypes.func.isRequired,
  label: PropTypes.string,
  sx: PropTypes.object,
  // What each preset holds ({"7D": "1,280"}), shown beside its name; a
  // preset without one shows none.
  optionCounts: PropTypes.object,
  // Called with true as the menu opens and false as it closes, so counts
  // are read only while it is open.
  onMenuChange: PropTypes.func,
};

export default DateRangePill;
