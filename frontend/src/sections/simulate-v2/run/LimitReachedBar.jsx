import { useState } from "react";
import PropTypes from "prop-types";
import { Button, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";

/*
  A run that stopped at its spending limit, read back on its results page:
  what didn't start (and wasn't charged), then "Raise limit and continue" —
  the same pattern as an Epoch's RaiseLimitBar: it opens the run plan for
  just those scenarios with a new limit; the finished ones aren't run or
  charged again — and Close.
*/
export default function LimitReachedBar({
  notStarted,
  total,
  voice,
  onRaise,
}) {
  const [closed, setClosed] = useState(false);
  if (closed || !notStarted) return null;
  const thing = voice ? "calls" : "conversations";
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={1.5}
      role="status"
      sx={{
        px: 3,
        py: 1,
        borderBottom: "1px solid",
        borderColor: "divider",
        bgcolor: "status.warning.bg",
        flexWrap: "wrap",
      }}
    >
      <Iconify
        icon="solar:wallet-money-linear"
        width={18}
        sx={{ color: "status.warning.fg", flexShrink: 0 }}
      />
      <Typography
        sx={{
          typography: "s2",
          fontWeight: 600,
          color: "text.primary",
          flex: 1,
          minWidth: 0,
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {`Stopped at limit · ${notStarted.toLocaleString()}${total ? ` of ${total.toLocaleString()}` : ""} ${thing} not started, not charged`}
      </Typography>
      <Stack direction="row" gap={1} alignItems="center" flexShrink={0}>
        <Button variant="contained" size="small" onClick={onRaise}>
          Raise limit and continue
        </Button>
        <Button
          variant="outlined"
          size="small"
          onClick={() => setClosed(true)}
          sx={{ color: "text.primary", borderColor: "divider" }}
        >
          Close
        </Button>
      </Stack>
    </Stack>
  );
}

LimitReachedBar.propTypes = {
  notStarted: PropTypes.number,
  total: PropTypes.number,
  voice: PropTypes.bool,
  onRaise: PropTypes.func,
};
