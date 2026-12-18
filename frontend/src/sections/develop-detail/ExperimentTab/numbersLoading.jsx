// While the leaderboard's numbers are still being read, a number cell shows
// a skeleton instead of an em dash that reads as "no value".
import React from "react";
import PropTypes from "prop-types";
import { Box, Link, Skeleton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { useCell } from "./cellContext";
import { rankPool } from "./leaderboardModel";
import { LeaderboardLegend } from "./LeaderboardFooter";

/** Wraps a summary cell so it shows a skeleton until the numbers load. */
export function withNumbersLoading(Cell) {
  const Wrapped = (params) => {
    const { context } = useCell(params);
    if (context?.numbers?.loading)
      return (
        <Skeleton
          data-testid="lb-cell-loading"
          variant="rounded"
          width="55%"
          height={16}
          sx={{ ml: "auto" }}
        />
      );
    return <Cell {...params} />;
  };
  Wrapped.displayName = `withNumbersLoading(${Cell.displayName || Cell.name || "Cell"})`;
  return Wrapped;
}

/**
 * Wraps a summary cell so a group row says `Best` and the group's best value
 * (the best finished run's), the run named in the tooltip, and no medal: the
 * group's values come from different runs, so it must not read as a run.
 * A run row keeps its own cell. Empty while no run has a value.
 * `valueOf(run, params)` gives the number, `pick` is "max" or "min",
 * `format(value)` gives its text and `sampleOf(run, params)` describes the
 * measurements behind that value, when known.
 */
export function withGroupBest(Cell, { valueOf, pick, format, sampleOf }) {
  const Wrapped = (params) => {
    // The live context (the grid's own `params.context` is read once and
    // goes stale as the numbers arrive).
    const { context } = useCell(params);
    if (!params?.node?.group) return <Cell {...params} />;
    const leaves = (params.node.allLeafChildren ?? [])
      .map((n) => n.data)
      .filter(Boolean);
    const scored = rankPool(leaves)
      .finished.map((r) => ({
        run: r,
        value: valueOf(r, { ...params, context }),
      }))
      .filter((x) => typeof x.value === "number" && Number.isFinite(x.value));
    if (!scored.length) return null;
    const best = scored.reduce((a, b) =>
      (pick === "max" ? b.value > a.value : b.value < a.value) ? b : a,
    );
    const text = format(best.value);
    const tip = `Best: ${best.run.label ?? ""} (${text})`;
    const sample = sampleOf?.(best.run, { ...params, context });
    const runsWord = `${scored.length} ${scored.length === 1 ? "run" : "runs"}`;
    const hover = `Best of ${runsWord}: ${best.run.label ?? ""} at ${text}${
      sample ? `, over ${sample}` : ""
    }`;
    return (
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="flex-end"
        sx={{ height: "100%", width: "100%" }}
      >
        <CustomTooltip show title={hover} size="small" placement="top" arrow>
          <Stack
            data-testid="group-best"
            direction="row"
            alignItems="center"
            justifyContent="flex-end"
            gap={0.75}
            aria-label={tip}
            tabIndex={0}
            sx={{ height: "100%", width: "100%" }}
          >
            <Typography
              data-testid="group-best-label"
              typography="s3"
              color="text.secondary"
            >
              Best
            </Typography>
            <Typography
              typography="s2"
              fontWeight="fontWeightMedium"
              sx={{ fontVariantNumeric: "tabular-nums" }}
            >
              {text}
            </Typography>
          </Stack>
        </CustomTooltip>
      </Stack>
    );
  };
  Wrapped.displayName = `withGroupBest(${Cell.displayName || Cell.name || "Cell"})`;
  return Wrapped;
}

/**
 * The numbers' read failed: a labelled line with Retry, where `Loading runs…`
 * stood. The runs keep their own totals meanwhile.
 */
export function NumbersLoadError({ onRetry, retrying = false, sx }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={0.75}
      role="alert"
      data-testid="lb-numbers-error"
      sx={{ minWidth: 0, ...sx }}
    >
      <Iconify
        icon="solar:danger-circle-linear"
        width={16}
        sx={{ color: "error.main", flexShrink: 0 }}
      />
      <Typography typography="s2" color="text.secondary">
        Couldn&apos;t load some run numbers.
      </Typography>
      {onRetry ? (
        <Link
          component="button"
          type="button"
          typography="s2"
          underline="hover"
          onClick={onRetry}
          disabled={retrying}
          data-testid="lb-numbers-retry"
          sx={{
            flexShrink: 0,
            "&:disabled": { color: "text.disabled", cursor: "default" },
          }}
        >
          {retrying ? "Retrying…" : "Retry"}
        </Link>
      ) : null}
    </Stack>
  );
}

NumbersLoadError.propTypes = {
  onRetry: PropTypes.func,
  retrying: PropTypes.bool,
  sx: PropTypes.object,
};

/**
 * The grid, with `Loading runs…` right above it while the numbers load. One
 * column that fills the grid slot (a flex row), so the line sits over the
 * table's own left edge and the table is at the same x loading and settled.
 */
export function LeaderboardGridWithLoadingLine({
  loading,
  error,
  onRetry,
  retrying,
  legend,
  children,
}) {
  return (
    <Box
      sx={{
        flex: 1,
        minWidth: 0,
        minHeight: 0,
        display: "flex",
        flexDirection: "column",
      }}
    >
      {/* The slot keeps its height loading and settled, so the table header
          stays at the same y. */}
      <Box
        data-testid="lb-loading-slot"
        sx={{
          minHeight: 24,
          flexShrink: 0,
          display: "flex",
          alignItems: "flex-start",
        }}
      >
        {loading ? (
          <Typography
            typography="s2"
            color="text.secondary"
            data-testid="lb-loading-line-top"
          >
            Loading runs…
          </Typography>
        ) : error ? (
          <NumbersLoadError onRetry={onRetry} retrying={retrying} />
        ) : null}
      </Box>
      {children}
      {legend && !loading ? (
        <Box sx={{ pt: 0.75, flexShrink: 0, alignSelf: "flex-start" }}>
          <LeaderboardLegend />
        </Box>
      ) : null}
    </Box>
  );
}

LeaderboardGridWithLoadingLine.propTypes = {
  loading: PropTypes.bool,
  error: PropTypes.bool,
  onRetry: PropTypes.func,
  retrying: PropTypes.bool,
  legend: PropTypes.bool,
  children: PropTypes.node,
};
