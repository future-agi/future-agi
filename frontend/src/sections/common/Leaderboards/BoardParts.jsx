// Small pieces the table, the phone cards and the run drawer share.
import React from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack, Tooltip, Typography } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import Iconify from "src/components/iconify";
import { metricTitle } from "./metricDisplay";

/**
 * A rank as a plain number. The one marker on a board is the star beside a
 * column's best value, so rank 1-3 get no medal of their own. `hash` writes
 * it as "#2" where no "#" column header names it (the phone cards).
 */
export function RankBadge({ rank, hash = false, label }) {
  if (rank == null)
    return (
      <Typography component="span" typography="s1" color="text.disabled">
        —
      </Typography>
    );
  return (
    <Typography
      component="span"
      typography="s1"
      sx={{ fontWeight: 600, color: "text.secondary" }}
      aria-label={label ?? `Rank ${rank}`}
    >
      {hash ? `#${rank}` : rank}
    </Typography>
  );
}
RankBadge.propTypes = {
  rank: PropTypes.number,
  hash: PropTypes.bool,
  label: PropTypes.string,
};

/** A thin bar for a score, `fraction` 0-1 (`height` px). Draws nothing without one. */
export function ScoreBar({ fraction, strong = false, height = 3, sx }) {
  if (fraction == null) return null;
  return (
    <Box
      data-testid="leaderboard-bar"
      aria-hidden="true"
      sx={{
        height,
        borderRadius: height / 2,
        bgcolor: "action.hover",
        overflow: "hidden",
        ...sx,
      }}
    >
      <Box
        sx={{
          height: 1,
          width: `${Math.round(fraction * 100)}%`,
          bgcolor: strong ? "text.secondary" : "text.disabled",
        }}
      />
    </Box>
  );
}
ScoreBar.propTypes = {
  fraction: PropTypes.number,
  strong: PropTypes.bool,
  height: PropTypes.number,
  sx: PropTypes.object,
};

/** True for a number every run records itself (latency, cost, tokens). */
export const isSystemMetric = (def) =>
  def?.kind === "system" || /^ops:/.test(String(def?.key ?? ""));

/**
 * A missing value, with the reason. An eval a run was not scored on is a muted
 * chip; a system number the run did not record (latency, cost, tokens) is a
 * plain dash whose tooltip says so.
 */
export function NoDataChip({ def }) {
  const title = metricTitle(def);
  if (isSystemMetric(def))
    return (
      <Tooltip title={`${title} wasn't recorded for this run`}>
        <Box
          component="span"
          tabIndex={0}
          data-testid="leaderboard-not-recorded"
          sx={{ color: "text.disabled", cursor: "help" }}
        >
          —
        </Box>
      </Tooltip>
    );
  // Another eval of that name has scores of its own.
  const others = def.ran_in
    ? " Other evals of the same name count separately."
    : "";
  return (
    <Tooltip
      title={`This run has no ${title} scores, so it isn't ranked by ${title}.${others}`}
    >
      <Box
        component="span"
        tabIndex={0}
        data-testid="leaderboard-no-data"
        sx={{
          display: "inline-flex",
          alignItems: "center",
          height: 18,
          px: 0.75,
          borderRadius: 9,
          bgcolor: "action.hover",
          color: "text.secondary",
          typography: "s3",
          whiteSpace: "nowrap",
          // A long experiment name is cut here, sooner on a phone, where the
          // title beside the chip has it whole; the tooltip has it too.
          ...(def.ran_in && {
            display: "inline-block",
            lineHeight: "18px",
            maxWidth: { xs: 130, sm: 240 },
            overflow: "hidden",
            textOverflow: "ellipsis",
            verticalAlign: "middle",
          }),
        }}
      >
        {def.ran_in ? `Not scored by ${title}` : "Not scored on this run"}
      </Box>
    </Tooltip>
  );
}
NoDataChip.propTypes = { def: PropTypes.object.isRequired };

/**
 * The one best-value marker: a boxed star. The table, the phone cards, the
 * list's leader and the legend all draw this same component.
 */
export function BestMark({ label = "Best in this column", size = 16 }) {
  return (
    <Box
      component="span"
      data-testid="leaderboard-best-marker"
      role="img"
      aria-label={label}
      title={label}
      sx={{
        display: "inline-flex",
        alignItems: "center",
        justifyContent: "center",
        width: size,
        height: size,
        border: 1,
        borderColor: "primary.main",
        borderRadius: 0.5,
        color: "primary.main",
        flexShrink: 0,
      }}
    >
      <Iconify icon="solar:star-linear" width={Math.round(size * 0.625)} />
    </Box>
  );
}
BestMark.propTypes = { label: PropTypes.string, size: PropTypes.number };

/** The one-line key for the marker shown beside each column's best value. */
export function BestLegend() {
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={0.75}
      data-testid="leaderboard-best-legend"
      sx={{ mt: -1 }}
    >
      <BestMark size={14} label="Best value marker" />
      <Typography typography="s3" color="text.secondary">
        best value in each column
      </Typography>
    </Stack>
  );
}

/**
 * The one "Edit datasets" button, on a board's unavailable-dataset banner and
 * on the list row that warns of the same thing. With `to` it links to the
 * board; else it calls `onClick`.
 */
export function EditDatasetsButton({ onClick, to, ...rest }) {
  return (
    <Button
      color="inherit"
      size="small"
      variant="outlined"
      startIcon={<Iconify icon="solar:pen-linear" width={13} />}
      {...(to ? { component: RouterLink, to } : { onClick })}
      sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
      {...rest}
    >
      Edit datasets
    </Button>
  );
}
EditDatasetsButton.propTypes = {
  onClick: PropTypes.func,
  to: PropTypes.string,
};
