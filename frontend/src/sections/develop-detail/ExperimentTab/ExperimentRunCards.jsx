// Phone Experiments tab (< 640px): one card per run with its name, source,
// headline numbers and an Open button, so no metric hides behind a sideways
// scroll. The wide table (LeaderboardGrid) stays for larger windows. Each
// card has a checkbox (when the tab passes `onToggleSelect`), so runs can be
// ticked for the toolbar's Compare as rows are in the table.
import React from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Checkbox,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import {
  provenanceOf,
  uploadSourceText,
} from "src/sections/common/Runs/provenanceModel";
import { FAB_GUTTER_PB } from "src/sections/common/ux/useFabGutter";
import HoverCard from "src/sections/common/ux/oneview/HoverCard";
import {
  getRunStatus,
  runProgressOf,
} from "src/sections/common/Runs/runStatus";
import {
  missingScoresOf,
  withEvalFailures,
} from "src/sections/experiment-detail/results/evalFailureShare";
import { BestMark } from "src/sections/common/Leaderboards/BoardParts";
import { fmtCost, fmtPct } from "src/sections/common/format/fmt";
import { secsOne } from "src/sections/common/Leaderboards/metricDisplay";
import { rankPool } from "./leaderboardModel";
import { runNameOf, runTitleOf, successFrom } from "./leaderboardVersions";
import { shownPerTask, shownTimeMs } from "./LeaderboardSummaryCells";
import { NumbersLoadError } from "./numbersLoading";
import { HEADLINE_TIP } from "./leaderboardColumns";

const isNum = (v) => typeof v === "number" && Number.isFinite(v);

// The table's three headline columns, in the table's order. `pick` is which
// end is best.
const COLUMNS = [
  {
    key: "success",
    label: "Success rate",
    tip: HEADLINE_TIP.success_rate,
    pick: "max",
    valueOf: (run, context) => successFrom(context?.numbers, run)?.rate,
    text: (v) => fmtPct(v),
  },
  {
    key: "cost",
    label: "Model cost per row",
    pick: "min",
    valueOf: (run, context) => shownPerTask(run, context),
    text: (v) => fmtCost(v),
  },
  {
    key: "time",
    label: "Median time",
    tip: HEADLINE_TIP.latency_p50,
    pick: "min",
    valueOf: (run, context) => shownTimeMs(run, context),
    text: (v) => secsOne(v),
  },
];

/** The run's headline numbers: the table's metrics, known ones only. */
const runCardMetrics = (run, context = null) =>
  COLUMNS.flatMap((col) => {
    const v = col.valueOf(run, context);
    return isNum(v)
      ? [{ key: col.key, label: col.label, text: col.text(v), tip: col.tip }]
      : [];
  });

/** True when any finished run has a headline number (else no medal to explain). */
export const anyHeadlineValue = (runs, context = null) =>
  rankPool(runs ?? []).finished.some((r) =>
    COLUMNS.some((col) => isNum(col.valueOf(r, context))),
  );

// The card's state word and, while it moves, its progress.
const STATE_WORD = {
  Completed: "Done",
  PartialCompleted: "Done",
  Cancelled: "Stopped",
  Failed: "Failed",
  NotStarted: "Queued",
  Queued: "Queued",
  Running: "Running",
  ExperimentEvaluation: "Scoring",
};

function RunStatusBadge({ run }) {
  const info = getRunStatus(run);
  const prog = runProgressOf(run);
  const word = withEvalFailures(
    STATE_WORD[info.key] ?? info.label,
    missingScoresOf([run]),
  );
  const moving = info.active && info.key !== "Queued" && prog.total > 0;
  return (
    <Box
      component="span"
      data-testid="run-card-status"
      data-status={info.key}
      sx={{
        px: 0.75,
        borderRadius: 0.5,
        typography: "s3",
        lineHeight: "16px",
        whiteSpace: "nowrap",
        bgcolor: "action.hover",
        color: "text.secondary",
        fontVariantNumeric: "tabular-nums",
      }}
    >
      {moving ? `${word} · ${prog.done}/${prog.total}` : word}
    </Box>
  );
}
RunStatusBadge.propTypes = { run: PropTypes.object.isRequired };

/** Which run holds the best value of each column (needs two to compare). */
const bestRunIds = (runs, context) => {
  const best = {};
  COLUMNS.forEach((col) => {
    const scored = rankPool(runs)
      .finished.map((r) => ({ id: r.run_id, v: col.valueOf(r, context) }))
      .filter((x) => isNum(x.v));
    if (scored.length < 2) return;
    best[col.key] = scored.reduce((a, b) =>
      (col.pick === "max" ? b.v > a.v : b.v < a.v) ? b : a,
    ).id;
  });
  return best;
};

function RunCard({ run, context, best, onOpenRow, selected, onToggleSelect }) {
  const title = runTitleOf(run) ?? runNameOf(run);
  // The run's number (`#2B`) leads the card, as it leads the table's row.
  const number = run.label && run.label !== title ? run.label : null;
  const source = uploadSourceText(provenanceOf(run));
  const metrics = runCardMetrics(run, context);
  return (
    <Box
      data-testid="experiment-run-card"
      data-run-id={run.run_id}
      data-selected={onToggleSelect ? String(Boolean(selected)) : undefined}
      sx={{
        border: 1,
        borderColor: selected ? "primary.main" : "divider",
        borderRadius: 1,
        p: 1.5,
        bgcolor: "background.paper",
      }}
    >
      <Stack direction="row" gap={1} alignItems="flex-start">
        {onToggleSelect ? (
          <Checkbox
            size="small"
            checked={Boolean(selected)}
            onChange={() => onToggleSelect(run)}
            inputProps={{
              "aria-label": `Select ${number ? `${number} ` : ""}${title}`,
            }}
            data-testid="run-card-select"
            sx={{ m: -0.75, mr: -0.5, flexShrink: 0 }}
          />
        ) : null}
        <Box sx={{ minWidth: 0, flex: 1 }}>
          <Stack direction="row" gap={0.75} alignItems="baseline">
            {number ? (
              <Typography
                data-testid="run-card-number"
                typography="m1"
                fontWeight="fontWeightSemiBold"
                color="text.secondary"
                sx={{ flexShrink: 0, fontVariantNumeric: "tabular-nums" }}
              >
                {number}
              </Typography>
            ) : null}
            <Typography
              typography="m1"
              fontWeight="fontWeightMedium"
              sx={{ minWidth: 0, overflowWrap: "anywhere" }}
            >
              {title}
            </Typography>
          </Stack>
          <Stack
            direction="row"
            gap={0.75}
            alignItems="center"
            flexWrap="wrap"
            sx={{ mt: 0.5 }}
          >
            <RunStatusBadge run={run} />
            {source ? (
              <Box
                component="span"
                data-testid="run-source-badge"
                sx={{
                  px: 0.75,
                  borderRadius: 0.5,
                  typography: "s3",
                  lineHeight: "16px",
                  bgcolor: "action.hover",
                  color: "text.secondary",
                }}
              >
                {source}
              </Box>
            ) : null}
          </Stack>
        </Box>
        {run.experiment_id || run.run_id ? (
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={() => onOpenRow(run)}
            sx={{ flexShrink: 0 }}
          >
            Open
          </Button>
        ) : (
          <Typography
            typography="s2"
            color="text.secondary"
            title="No linked experiment"
            noWrap
          >
            No linked experiment
          </Typography>
        )}
      </Stack>
      {context?.numbers?.loading ? (
        <Box
          data-testid="run-card-loading"
          sx={{
            mt: 1.25,
            display: "grid",
            gridTemplateColumns: `repeat(${COLUMNS.length}, minmax(0, 1fr))`,
            gap: 1,
          }}
        >
          {COLUMNS.map((col) => (
            <Skeleton key={col.key} variant="rounded" height={34} />
          ))}
        </Box>
      ) : metrics.length ? (
        <Box
          data-testid="run-card-metrics"
          sx={{
            mt: 1.25,
            display: "grid",
            // One row, one cell per metric shown (three at most): never an
            // empty cell beside a lone third metric.
            gridTemplateColumns: `repeat(${metrics.length}, minmax(0, 1fr))`,
            gap: 1,
          }}
        >
          {metrics.map(({ key, label, text, tip }) => (
            <Box key={key} sx={{ minWidth: 0 }}>
              {tip ? (
                <HoverCard
                  trigger={label}
                  triggerProps={{ "data-testid": "run-card-metric-label" }}
                  // The surrounding Popper already supplies the tooltip role.
                  cardProps={{ role: undefined }}
                  triggerSx={{
                    display: "inline-block",
                    typography: "s3",
                    color: "text.secondary",
                    overflowWrap: "anywhere",
                    cursor: "help",
                    textDecoration: "underline dotted",
                    textUnderlineOffset: "3px",
                  }}
                  placement="top"
                  maxWidth={240}
                >
                  {tip}
                </HoverCard>
              ) : (
                <Typography
                  data-testid="run-card-metric-label"
                  typography="s3"
                  color="text.secondary"
                  sx={{ overflowWrap: "anywhere" }}
                >
                  {label}
                </Typography>
              )}
              <Stack direction="row" alignItems="center" gap={0.5}>
                <Typography
                  typography="m2"
                  fontWeight="fontWeightMedium"
                  sx={{ fontVariantNumeric: "tabular-nums" }}
                >
                  {text}
                </Typography>
                {best?.[key] === run.run_id ? (
                  <Box
                    component="span"
                    data-testid="run-card-medal"
                    sx={{ display: "inline-flex" }}
                  >
                    <BestMark size={14} />
                  </Box>
                ) : null}
              </Stack>
            </Box>
          ))}
        </Box>
      ) : (
        <Typography typography="s2" color="text.secondary" sx={{ mt: 1.25 }}>
          Not scored yet
        </Typography>
      )}
    </Box>
  );
}

RunCard.propTypes = {
  run: PropTypes.object.isRequired,
  best: PropTypes.object,
  context: PropTypes.object,
  onOpenRow: PropTypes.func.isRequired,
  selected: PropTypes.bool,
  onToggleSelect: PropTypes.func,
};

export default function ExperimentRunCards({
  runs = [],
  context = null,
  onOpenRow,
  selectedIds = null,
  onToggleSelect,
}) {
  const best = bestRunIds(runs, context);
  const ticked = new Set(selectedIds ?? []);
  if (!runs.length)
    return (
      <Typography typography="s1" color="text.secondary" sx={{ p: 2 }}>
        No runs to show
      </Typography>
    );
  return (
    // Let the last card scroll clear of Ask AI and the selection bar.
    <Box
      sx={{ pb: `calc(${FAB_GUTTER_PB} + var(--fa-selection-gutter, 0px))` }}
    >
      {context?.numbers?.loading ? (
        <Typography
          typography="s3"
          color="text.secondary"
          data-testid="lb-loading-line-top"
          sx={{ px: 1.5, pt: 1 }}
        >
          Loading runs…
        </Typography>
      ) : context?.numbers?.matrixError ? (
        <NumbersLoadError
          onRetry={context.numbers.retry}
          retrying={Boolean(context.numbers.retrying)}
          sx={{ px: 1.5, pt: 1 }}
        />
      ) : null}
      {onToggleSelect && runs.length >= 2 && ticked.size === 0 ? (
        <Typography
          typography="s3"
          color="text.secondary"
          data-testid="run-cards-select-hint"
          sx={{ px: 1.5, pt: 1 }}
        >
          Select two or more runs to compare them.
        </Typography>
      ) : null}
      <Stack gap={1.25} data-testid="experiment-run-cards" sx={{ p: 1.5 }}>
        {runs.map((run) => (
          <RunCard
            key={run.run_id}
            run={run}
            context={context}
            best={best}
            onOpenRow={onOpenRow}
            selected={ticked.has(run.run_id)}
            onToggleSelect={onToggleSelect}
          />
        ))}
      </Stack>
      {Object.keys(best).length ? (
        <Stack
          direction="row"
          alignItems="center"
          gap={0.75}
          data-testid="run-cards-legend"
          sx={{ px: 1.5, pb: 1.5 }}
        >
          <BestMark size={14} label="Best value marker" />
          <Typography typography="s3" color="text.secondary">
            best value in each column
          </Typography>
        </Stack>
      ) : null}
    </Box>
  );
}

ExperimentRunCards.propTypes = {
  runs: PropTypes.array,
  context: PropTypes.object,
  onOpenRow: PropTypes.func.isRequired,
  // The ticked runs' ids; with `onToggleSelect`, each card has a checkbox.
  selectedIds: PropTypes.arrayOf(PropTypes.string),
  onToggleSelect: PropTypes.func,
};
