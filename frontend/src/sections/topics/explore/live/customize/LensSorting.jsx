import React from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  LinearProgress,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import { failedText, sortingPct } from "./lensModel";

// A new grouping while its first sort runs: "<name> · Sorting 30 days ·
// 41%" over a progress bar. With no groups read yet, skeleton rows stand in
// for them; they fill in as units are sorted. A first sort that failed
// says so, rather than leaving an empty page.

export default function LensSorting({ lens, empty = false, onSettings }) {
  const pct = sortingPct(lens);
  if (pct == null && lens.failed)
    return (
      <Alert
        severity="warning"
        action={
          onSettings && (
            <Button color="inherit" size="small" onClick={onSettings}>
              Settings
            </Button>
          )
        }
      >
        {failedText(lens.name)}
      </Alert>
    );
  if (pct == null) return null;
  return (
    <Stack gap={1.5} role="status" aria-label={`${lens.name} is sorting`}>
      <Box>
        <Typography variant="s1" sx={{ fontWeight: 500, mb: 0.75 }}>
          {`${lens.name} · Sorting 30 days · ${pct}%`}
        </Typography>
        <LinearProgress
          variant="determinate"
          value={pct}
          aria-label={`Sorting ${lens.name}`}
        />
      </Box>
      {empty && (
        <Stack gap={1} aria-hidden="true">
          {[0, 1, 2, 3, 4].map((i) => (
            <Skeleton key={i} variant="rounded" height={28} />
          ))}
        </Stack>
      )}
    </Stack>
  );
}

LensSorting.propTypes = {
  lens: PropTypes.shape({
    name: PropTypes.string,
    sorting: PropTypes.object,
    failed: PropTypes.bool,
  }).isRequired,
  // No groups read yet: skeleton rows stand in for them.
  empty: PropTypes.bool,
  // Opens Topics settings, where a failed grouping is turned off.
  onSettings: PropTypes.func,
};
