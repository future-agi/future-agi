// A run's scores on this board, read from rows the board already has. A right
// drawer on desktop, a bottom sheet on phones. Escape closes it.
import { agoText } from "./relativeTime";
import React, { useEffect, useState } from "react";
import { flushSync } from "react-dom";
import PropTypes from "prop-types";
import { Link as RouterLink, useLocation } from "react-router-dom";
import {
  Box,
  Button,
  IconButton,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "src/components/side-drawer";
import { fmtTimeAbsolute } from "src/sections/common/format/fmt";
import TagChips from "src/sections/common/Tags/TagChips";
import { isSystemMetric, NoDataChip, RankBadge, ScoreBar } from "./BoardParts";
import { columnStats, rankOnMetric } from "./boardStats";
import {
  canCompareRuns,
  compareRunsHref,
  experimentHref,
  isModifiedClick,
} from "./runHref";
import LeaderboardProvenance from "./LeaderboardProvenance";
import useIsPhone from "./useIsPhone";
import {
  barScale,
  columnCaption,
  columnValueFormatter,
  declaredUnit,
  metricTitle,
  splitRunName,
} from "./metricDisplay";

const runsWord = (count) => (count === 1 ? "run" : "runs");

/**
 * What a metric rank counts, so two ranks with different totals read
 * clearly: "Rank 3 of 3 runs with Latency" for a measured number, "Rank 2 of
 * 5 scored runs" for an eval.
 */
function metricRankText(def, rank, count) {
  if (rank == null) return null;
  return isSystemMetric(def) || declaredUnit(def)
    ? `Rank ${rank} of ${count} ${runsWord(count)} with ${metricTitle(def)}`
    : `Rank ${rank} of ${count} scored ${runsWord(count)}`;
}

// Where the run came from: its model, prompt version, experiment and when it
// was made. A fact the run does not have is left out.
function RunContext({ run, model, prompt }) {
  const facts = [
    ["Model", model],
    ["Prompt version", prompt],
    ["Experiment", run.experiment_name],
    [
      "Created",
      run.created_at ? (
        <Tooltip
          title={fmtTimeAbsolute(run.created_at)}
          placement="right"
          // Beside the value, so it covers neither the Created label above
          // it nor the row below.
          slotProps={{
            popper: {
              modifiers: [{ name: "offset", options: { offset: [0, 8] } }],
            },
          }}
        >
          <span tabIndex={0} data-testid="leaderboard-run-created">
            {agoText(run.created_at)}
          </span>
        </Tooltip>
      ) : null,
    ],
  ].filter(([, value]) => value);
  if (!facts.length) return null;
  return (
    <Box
      component="dl"
      data-testid="leaderboard-run-context"
      sx={{
        m: 0,
        my: 1,
        display: "grid",
        gridTemplateColumns: "auto 1fr",
        columnGap: 2,
        rowGap: 0.5,
      }}
    >
      {facts.map(([label, value]) => (
        <React.Fragment key={label}>
          <Typography
            component="dt"
            typography="s1"
            color="text.secondary"
            sx={{ m: 0 }}
          >
            {label}
          </Typography>
          <Typography
            component="dd"
            typography="s1"
            sx={{ m: 0, overflowWrap: "anywhere" }}
          >
            {value}
          </Typography>
        </React.Fragment>
      ))}
    </Box>
  );
}
RunContext.propTypes = {
  run: PropTypes.object.isRequired,
  model: PropTypes.string,
  prompt: PropTypes.string,
};

export default function LeaderboardRunDrawer({
  board,
  run,
  tagsByName,
  onClose,
}) {
  const phone = useIsPhone();
  const { pathname, search } = useLocation();
  // Open full results removes the drawer at once, before the next page
  // loads, so it is not left over that page's loading state.
  const [leaving, setLeaving] = useState(false);
  const peerRuns = (board?.rows ?? []).filter((candidate) =>
    canCompareRuns(run, candidate),
  );
  const hasOtherDatasetRuns =
    peerRuns.length === 0 &&
    (board?.rows ?? []).some(
      (candidate) => candidate.run_id && candidate.run_id !== run?.run_id,
    );
  const [comparePeerId, setComparePeerId] = useState("");
  useEffect(() => {
    setLeaving(false);
    setComparePeerId(peerRuns[0]?.run_id ?? "");
  }, [run?.run_id]); // eslint-disable-line react-hooks/exhaustive-deps
  const comparePeer =
    peerRuns.find((candidate) => candidate.run_id === comparePeerId) ??
    peerRuns[0] ??
    null;
  const columns = board?.columns ?? [];
  // Every run scored on a metric counts toward its "of N", including runs the
  // ranking metric left unranked.
  const stats = columnStats(columns, [
    ...(board?.rows ?? []),
    ...(board?.unranked ?? []),
  ]);
  const { model, prompt } = splitRunName(run?.name);
  // The header rank is the board's ranking, among the runs it ranks.
  const ranked = board?.rows?.length ?? 0;
  const rankedBy = columns.find(
    (c) => c.key === (board?.sort?.column ?? board?.definition?.sort?.column),
  );
  const rankLabel =
    run?.rank != null
      ? [
          `Rank ${run.rank} of ${ranked} ${runsWord(ranked)}`,
          rankedBy ? `by ${metricTitle(rankedBy)}` : null,
        ]
          .filter(Boolean)
          .join(" ")
      : undefined;
  const openFull = (event) => {
    if (isModifiedClick(event)) return;
    flushSync(() => {
      setLeaving(true);
      onClose();
    });
  };
  if (leaving) return null;
  return (
    <SideDrawer
      anchor={phone ? "bottom" : "right"}
      size="sm"
      open={Boolean(run)}
      onClose={onClose}
      PaperProps={{
        "data-testid": "leaderboard-run-drawer",
        sx: phone
          ? {
              width: "100%",
              maxHeight: "85vh",
              borderTopLeftRadius: 8,
              borderTopRightRadius: 8,
            }
          : undefined,
      }}
    >
      {run && (
        <Stack gap={2} sx={{ p: 2, overflowY: "auto" }}>
          <Stack direction="row" alignItems="flex-start" gap={1}>
            <Box sx={{ pt: 0.25 }}>
              <RankBadge rank={run.rank} hash label={rankLabel} />
            </Box>
            <Box sx={{ minWidth: 0, flex: 1 }}>
              <Typography
                component="h2"
                typography="m1"
                sx={{ overflowWrap: "anywhere" }}
              >
                {model || run.name}
              </Typography>
              {prompt && (
                <Typography typography="s1" color="text.secondary">
                  {prompt}
                </Typography>
              )}
            </Box>
            <IconButton
              size="small"
              aria-label="Close"
              data-testid="leaderboard-run-drawer-close"
              onClick={onClose}
            >
              <Iconify icon="solar:close-circle-linear" width={18} />
            </IconButton>
          </Stack>
          <Stack gap={0.5}>
            {run.dataset && (
              <Typography typography="s1" color="text.secondary">
                {`Dataset: ${run.dataset}`}
              </Typography>
            )}
            <RunContext run={run} model={model} prompt={prompt} />
            {(run.tags ?? []).length > 0 && (
              <TagChips
                tags={run.tags.map(
                  (n) => tagsByName?.[n] ?? { id: n, name: n },
                )}
                max={6}
              />
            )}
          </Stack>
          <Stack gap={1.5} data-testid="leaderboard-run-metrics">
            {columns.map((c) => {
              const v = run.values?.[c.key];
              const has = Number.isFinite(v);
              const values = stats[c.key]?.values ?? [];
              const rank = rankOnMetric(c, v, values);
              const scale = barScale(c, v, values);
              return (
                <Box key={c.key} data-col={c.key}>
                  <Stack direction="row" justifyContent="space-between" gap={1}>
                    <Typography typography="s1">{metricTitle(c)}</Typography>
                    {has ? (
                      <Typography
                        typography="s1"
                        sx={{
                          fontWeight: 600,
                          fontVariantNumeric: "tabular-nums",
                        }}
                      >
                        {columnValueFormatter(c, values)(v)}
                      </Typography>
                    ) : (
                      <NoDataChip def={c} />
                    )}
                  </Stack>
                  {!has && isSystemMetric(c) && (
                    // The drawer has room to say why, so a phone reader does
                    // not need the dash's tooltip.
                    <Typography
                      typography="s3"
                      color="text.secondary"
                      data-testid="leaderboard-run-not-recorded"
                    >
                      {`${metricTitle(c)} wasn't recorded for this run.`}
                    </Typography>
                  )}
                  {scale && (
                    <>
                      <ScoreBar
                        fraction={scale.fraction}
                        height={8}
                        sx={{ mt: 0.5 }}
                      />
                      <Stack
                        direction="row"
                        justifyContent="space-between"
                        data-testid="leaderboard-bar-scale"
                        sx={{ mb: 0.5 }}
                      >
                        <Typography typography="s3" color="text.secondary">
                          {scale.startLabel}
                        </Typography>
                        <Typography typography="s3" color="text.secondary">
                          {scale.endLabel}
                        </Typography>
                      </Stack>
                    </>
                  )}
                  <Typography typography="s3" color="text.tertiary">
                    {[
                      columnCaption(c),
                      run.n?.[c.key] != null ? `n = ${run.n[c.key]}` : null,
                      metricRankText(c, rank, values.length),
                    ]
                      .filter(Boolean)
                      .join(" · ")}
                  </Typography>
                </Box>
              );
            })}
          </Stack>
          <LeaderboardProvenance variant="drawer" sortColumn={rankedBy} />
          {comparePeer && (
            <Stack
              gap={1}
              data-testid="leaderboard-drawer-compare"
              sx={{
                p: 1.25,
                borderRadius: 1,
                border: 1,
                borderColor: "divider",
              }}
            >
              <Typography typography="s2" fontWeight={600}>
                Compare against another run
              </Typography>
              <TextField
                select
                size="small"
                fullWidth
                label="Comparison run"
                value={comparePeer.run_id}
                onChange={(e) => setComparePeerId(e.target.value)}
                inputProps={{ "data-testid": "leaderboard-drawer-compare-select" }}
              >
                {peerRuns.map((peer) => (
                  <MenuItem key={peer.run_id} value={peer.run_id}>
                    {peer.name || peer.label}
                  </MenuItem>
                ))}
              </TextField>
              <Button
                component={RouterLink}
                to={
                  compareRunsHref(run, comparePeer, {
                    metric: rankedBy?.key,
                    from: `${pathname}${search}`,
                  }) || "#"
                }
                onClick={openFull}
                variant="contained"
                size="small"
                data-testid="leaderboard-drawer-compare-link"
              >
                Compare runs
              </Button>
            </Stack>
          )}
          {hasOtherDatasetRuns && (
            <Typography
              typography="s3"
              color="text.secondary"
              data-testid="leaderboard-drawer-compare-unavailable"
            >
              Only runs on the same dataset can be compared side-by-side.
            </Typography>
          )}
          <Button
            component={RouterLink}
            to={experimentHref(run, { from: `${pathname}${search}` })}
            onClick={openFull}
            variant="outlined"
            data-testid="leaderboard-run-open-full"
            endIcon={<Iconify icon="solar:alt-arrow-right-linear" width={16} />}
          >
            Open full results
          </Button>
        </Stack>
      )}
    </SideDrawer>
  );
}

LeaderboardRunDrawer.propTypes = {
  board: PropTypes.object,
  run: PropTypes.object,
  tagsByName: PropTypes.object,
  onClose: PropTypes.func.isRequired,
};
