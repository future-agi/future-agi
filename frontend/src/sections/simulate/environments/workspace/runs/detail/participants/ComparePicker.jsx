import { useState } from "react";
import PropTypes from "prop-types";
import { IconButton, Menu, MenuItem, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { TRIAL_ROUTES_COPY as C } from "../callTraces.constants";

/*
  Beside the suggested pair: any other trial of the scenario to compare the open one with, each named with how it
  went at the split. A trial the server didn't compare is listed but can't be picked. Shown only when there is a
  choice to make, more than one other trial.
*/
export default function ComparePicker({ trials, split, splitKind, onPick }) {
  const [anchor, setAnchor] = useState(null);
  if (trials.length < 2) return null;
  return (
    <>
      <IconButton
        size="small"
        aria-label={C.compareAnother}
        aria-haspopup="menu"
        aria-expanded={anchor ? "true" : undefined}
        onClick={(e) => setAnchor(e.currentTarget)}
        sx={{ p: 0.25, ml: -0.75, color: "text.secondary" }}
      >
        <Iconify icon="solar:alt-arrow-down-linear" width={14} />
      </IconButton>
      <Menu
        anchorEl={anchor}
        open={!!anchor}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{ paper: { sx: { minWidth: 180, mt: 0.5 } } }}
      >
        {trials.map((one) => {
          const at = one.cells?.[split.column];
          return (
            <MenuItem
              key={one.number}
              dense
              disabled={!one.cells}
              // Disabled only blocks the pointer in CSS; an uncompared trial is never picked whatever fires the click.
              onClick={() => {
                if (!one.cells) return;
                setAnchor(null);
                onPick(one);
              }}
              sx={{ gap: 2, justifyContent: "space-between" }}
            >
              <Typography sx={{ typography: "s1" }}>
                {C.trialN(one.number)}
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                {at
                  ? C.cell(at.state, splitKind, at.count)
                  : C.notComparedShort}
              </Typography>
            </MenuItem>
          );
        })}
      </Menu>
    </>
  );
}

ComparePicker.propTypes = {
  // The scenario's other trials, as the trial-routes endpoint lists them.
  trials: PropTypes.array.isRequired,
  // The server's first split: the column each trial's end there is read from.
  split: PropTypes.shape({ column: PropTypes.number.isRequired }).isRequired,
  // The split column's kind, for its words ("Asked", "Called").
  splitKind: PropTypes.string.isRequired,
  // (trial) → that trial side by side with the open one.
  onPick: PropTypes.func.isRequired,
};
