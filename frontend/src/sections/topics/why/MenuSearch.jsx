import React from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";
import FormSearchField from "src/components/FormSearchField/FormSearchField";

// The search box at the top of a toolbar menu ("Search numbers…"). It takes
// the focus when the menu opens; typing filters the items below, and the
// arrow keys move from it to them, so the menu's own type-ahead never takes
// a letter meant for the box. Escape closes the menu as before.

// Keys the menu handles from the box: moving to its items and closing.
const MENU_KEYS = new Set(["ArrowDown", "ArrowUp", "Escape", "Tab"]);

export default function MenuSearch({ value, onChange, label }) {
  return (
    <Box
      sx={{ px: 1.5, pt: 0.5, pb: 1 }}
      onKeyDown={(event) => {
        if (!MENU_KEYS.has(event.key)) event.stopPropagation();
      }}
    >
      <FormSearchField
        searchQuery={value}
        onChange={(event) => onChange(event.target.value)}
        placeholder={label}
        autoFocus
        fullWidth
        inputProps={{ "aria-label": label }}
      />
    </Box>
  );
}

// The menu's first child, but never the item it highlights or focuses.
MenuSearch.muiSkipListHighlight = true;

MenuSearch.propTypes = {
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  /** "Search numbers…": its accessible name and its placeholder. */
  label: PropTypes.string.isRequired,
};
