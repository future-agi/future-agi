import React from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import {
  Box,
  Button,
  CircularProgress,
  LinearProgress,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { shortDay } from "../exploreModel";
import { panel } from "../TopicAttention";

// A topic just added (from Reports, review or a split) while its last 30
// days are sorted into it: how many sessions match so far and how far the
// sort has got, the days filling in, then Back and Remove topic.

export default function TopicSortingCard({
  sorting,
  matched = 0,
  days = [],
  units = "sessions",
  back,
  onRemove,
}) {
  // Before the sort has counted what it reads (0 of 0), it has no percent:
  // the bar runs without one.
  const pct =
    Number.isFinite(sorting?.pct) && sorting?.total > 0
      ? Math.max(0, Math.min(1, sorting.pct))
      : null;
  const counts = days.map((day) => Number(day.sessions) || 0);
  const max = Math.max(1, ...counts);
  return (
    <Stack gap={2}>
      <Stack
        gap={1.25}
        sx={{ ...panel, p: 2 }}
        component="section"
        aria-label="Sorting this topic"
      >
        <Stack direction="row" alignItems="center" gap={1}>
          <CircularProgress size={14} aria-hidden="true" />
          <Tooltip
            arrow
            describeChild
            title={`Every ${units.replace(/s$/, "")} from the last 30 days is checked, then every new one within ~10 min. The page fills in when it finishes.`}
          >
            <Typography variant="s1" sx={{ flex: 1 }}>
              {formatCount(matched)} {units} match so far
            </Typography>
          </Tooltip>
          {pct != null && (
            <Typography variant="s1" sx={{ fontWeight: 600 }}>
              {Math.round(pct * 100)}%
            </Typography>
          )}
        </Stack>
        <LinearProgress
          variant={pct == null ? "indeterminate" : "determinate"}
          value={pct == null ? undefined : pct * 100}
          aria-label={`Sorting the last 30 days into this topic${pct == null ? "" : `, ${Math.round(pct * 100)}%`}`}
        />
        {counts.length > 0 && (
          <Box
            aria-hidden="true"
            data-testid="sorting-days"
            sx={{
              display: "flex",
              alignItems: "flex-end",
              gap: "2px",
              height: 36,
            }}
          >
            {days.map((day, i) => (
              <Box
                key={day.date}
                title={`${shortDay(day.date)} · ${formatCount(counts[i])}`}
                sx={{
                  flex: "1 1 0",
                  height: `${Math.max(4, (counts[i] / max) * 100)}%`,
                  borderRadius: "2px 2px 0 0",
                  bgcolor: counts[i] ? "primary.main" : "action.hover",
                  opacity: counts[i] ? 0.7 : 1,
                }}
              />
            ))}
          </Box>
        )}
      </Stack>
      <Stack direction="row" gap={1}>
        {back && (
          <Button
            component={RouterLink}
            to={back}
            variant="outlined"
            color="inherit"
            size="small"
          >
            Back
          </Button>
        )}
        {onRemove && (
          <Button color="inherit" size="small" onClick={onRemove}>
            Remove topic
          </Button>
        )}
      </Stack>
    </Stack>
  );
}
TopicSortingCard.propTypes = {
  // {done, total, pct}: how far the sort has got.
  sorting: PropTypes.object,
  // The sessions sorted into the topic so far.
  matched: PropTypes.number,
  // The series' days: [{date, sessions}].
  days: PropTypes.array,
  units: PropTypes.string,
  back: PropTypes.string,
  onRemove: PropTypes.func,
};
