import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Collapse from "@mui/material/Collapse";

// A filter bar's fields. At 640px and above they sit in the bar as they
// are. Below it, a long row of them would stack into a wall that pushes the
// list far down, so they fold behind one "Filters" button; their state and
// behaviour stay with the caller.
//
// `more` holds a bar's rarer filters. At 640px and above they wait behind a
// "More filters" button (with the count of those set) so the bar stays one
// row; below it they join the others behind "Filters".
export default function NarrowFilters({
  narrow,
  activeCount = 0,
  more = null,
  moreActiveCount = 0,
  children,
}) {
  const [open, setOpen] = useState(false);
  const panelId = useId();
  if (!narrow && !more) return <>{children}</>;
  if (!narrow)
    return (
      <>
        {children}
        <Button
          size="medium"
          variant="outlined"
          aria-expanded={open}
          aria-controls={panelId}
          onClick={() => setOpen((prev) => !prev)}
          sx={{ flexShrink: 0 }}
        >
          {moreActiveCount > 0
            ? `More filters (${moreActiveCount})`
            : "More filters"}
        </Button>
        {open && (
          <Box
            id={panelId}
            sx={{
              display: "flex",
              flexWrap: "wrap",
              gap: 1,
              flexBasis: "100%",
            }}
          >
            {more}
          </Box>
        )}
      </>
    );
  return (
    <Box sx={{ width: "100%" }}>
      <Button
        size="medium"
        variant="outlined"
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => setOpen((prev) => !prev)}
      >
        {activeCount > 0 ? `Filters (${activeCount})` : "Filters"}
      </Button>
      <Collapse in={open} unmountOnExit>
        <Box
          id={panelId}
          sx={{ display: "flex", flexWrap: "wrap", gap: 1, pt: 1 }}
        >
          {children}
          {more}
        </Box>
      </Collapse>
    </Box>
  );
}

NarrowFilters.propTypes = {
  narrow: PropTypes.bool,
  activeCount: PropTypes.number,
  more: PropTypes.node,
  moreActiveCount: PropTypes.number,
  children: PropTypes.node,
};
