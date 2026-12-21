import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  MenuItem,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TextField,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";

import { denominatorLine, missingPartsOf } from "./askModel";

/*
  Which trials an ask reads: all of this run's trials, or only the failed or
  passed ones. Other finished runs of the environment can't be added yet, so
  Runs shows this run only. Then the exact count, and why the trials that
  can't be read are missing, before anything is spent.
*/
export const FieldLabel = ({ children }) => (
  <Typography
    sx={{ typography: "s1", fontWeight: 500, color: "text.primary", mb: 0.75 }}
  >
    {children}
  </Typography>
);
FieldLabel.propTypes = { children: PropTypes.node };

const cellSx = { typography: "s1", color: "text.secondary", py: 0, px: 1.5 };
const headSx = {
  typography: "s2",
  fontWeight: 500,
  color: "text.tertiary",
  bgcolor: "transparent",
  height: TABLE_HEADER_HEIGHT.default,
  py: 0,
  px: 1.5,
};

export default function ScopePicker({ scope, options, onScope, runLabel }) {
  return (
    <>
      <Box>
        <FieldLabel>Which trials</FieldLabel>
        <TextField
          select
          size="small"
          value={scope}
          onChange={(event) => onScope(event.target.value)}
          sx={{ minWidth: 320, maxWidth: "100%" }}
          inputProps={{ "aria-label": "Which trials" }}
        >
          {options.map((one) => (
            <MenuItem key={one.value} value={one.value}>
              {one.label} · {one.n}
            </MenuItem>
          ))}
        </TextField>
        <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.75 }}>
          From {runLabel}
        </Typography>
      </Box>

      <Box>
        <FieldLabel>Runs</FieldLabel>
        {/* Reading other finished runs comes later; this run only for now. */}
        <TextField
          select
          size="small"
          disabled
          value="this"
          sx={{ minWidth: 320, maxWidth: "100%" }}
          inputProps={{ "aria-label": "Runs" }}
        >
          <MenuItem value="this">{runLabel} only</MenuItem>
        </TextField>
        <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.75 }}>
          This run only for now
        </Typography>
      </Box>
    </>
  );
}
ScopePicker.propTypes = {
  scope: PropTypes.string.isRequired,
  options: PropTypes.arrayOf(
    PropTypes.shape({
      value: PropTypes.string,
      label: PropTypes.string,
      n: PropTypes.number,
    }),
  ).isRequired,
  onScope: PropTypes.func.isRequired,
  runLabel: PropTypes.string.isRequired,
};

/**
 * The exact selection: how many trials will be read of those requested, and
 * the parts missing on the rest. `checked` is the check's first question
 * (every question reads the same parts), or null before a check.
 */
export function ScopeReview({ requested, checked, checking }) {
  const [showMissing, setShowMissing] = useState(false);
  const ready = checked ? checked.ready : null;
  const skipped = checked ? checked.unmeasured + checked.not_applicable : 0;
  const missing = missingPartsOf(checked);
  return (
    <Box>
      <FieldLabel>Trials to evaluate</FieldLabel>
      <Typography sx={{ typography: "s1", color: "text.primary" }}>
        {ready == null
          ? `${requested} requested${checking ? " · checking…" : ""}`
          : denominatorLine({ evaluated: ready, requested })}
      </Typography>
      {skipped > 0 && (
        <Box sx={{ mt: 0.75 }}>
          <Typography sx={{ typography: "s1", color: "text.secondary" }}>
            {`${skipped} ${skipped === 1 ? "trial" : "trials"} can't be read — counted as skipped`}
          </Typography>
          {missing.length > 0 && (
            <Button
              size="small"
              variant="outlined"
              onClick={() => setShowMissing((v) => !v)}
              endIcon={
                <Iconify
                  icon={
                    showMissing
                      ? "solar:alt-arrow-up-linear"
                      : "solar:alt-arrow-down-linear"
                  }
                  width={14}
                />
              }
              sx={{ mt: 1, color: "text.primary" }}
            >
              {showMissing ? "Hide missing inputs" : "Show missing inputs"}
            </Button>
          )}
          {showMissing && (
            <Table size="small" sx={{ mt: 1, maxWidth: 560 }}>
              <TableHead>
                <TableRow>
                  <TableCell sx={{ ...headSx, width: 160 }}>Missing</TableCell>
                  <TableCell sx={headSx}>Why</TableCell>
                  <TableCell align="right" sx={{ ...headSx, width: 80 }}>
                    Trials
                  </TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {missing.map((m) => (
                  <TableRow key={m.key} sx={{ height: ROW_HEIGHT.default }}>
                    <TableCell
                      sx={{ ...cellSx, color: "text.primary", fontWeight: 500 }}
                    >
                      {m.part}
                    </TableCell>
                    <TableCell sx={cellSx}>
                      {m.why}
                      {m.trials?.length > 0 && (
                        <Typography
                          sx={{
                            typography: "s3",
                            color: "text.tertiary",
                            mt: 0.25,
                          }}
                        >
                          {m.trials.join(", ")}
                        </Typography>
                      )}
                    </TableCell>
                    <TableCell
                      align="right"
                      sx={{ ...cellSx, fontVariantNumeric: "tabular-nums" }}
                    >
                      {m.n}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </Box>
      )}
    </Box>
  );
}
ScopeReview.propTypes = {
  requested: PropTypes.number.isRequired,
  checked: PropTypes.shape({
    ready: PropTypes.number,
    unmeasured: PropTypes.number,
    not_applicable: PropTypes.number,
    by_kind: PropTypes.object,
  }),
  checking: PropTypes.bool,
};
