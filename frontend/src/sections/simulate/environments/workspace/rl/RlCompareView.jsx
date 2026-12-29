import PropTypes from "prop-types";
import { Box, Button, Skeleton, Stack, Typography } from "@mui/material";
import ErrorState from "src/components/error-state/ErrorState";
import Iconify from "src/components/iconify";
import { rlTrainingKeys } from "src/api/rl-training/keys";
import { useCompare, useTrainingRuns } from "src/api/rl-training/trainingRuns";
import RlCompareChips, {
  RlCompareChipsSkeleton,
} from "./compare/RlCompareChips";
import RlCompareScores from "./compare/RlCompareScores";
import RlCompareTable, {
  RlCompareTableSkeleton,
} from "./compare/RlCompareTable";
import { RlTabError } from "./runView/RlTabStates";
import { RL_COMPARE_COPY, RL_COMPARE_MAX, RL_RUNS_COPY } from "./rl.constants";
import useOpenRunsRefresh from "./useOpenRunsRefresh";

const COPY = RL_COMPARE_COPY;

// The loading body under the header, so an error in its place keeps the frame: the chips'
// 8px gap and 30px row, then the hairline, the scores (84) and the six-row table (331, as
// measured), each after a 16px gap, less the one 16px gap the error block keeps.
const SKELETON_HEIGHT = 8 + 30 + (16 + 1) + (16 + 84) + (16 + 331) - 16;

/*
  Training runs side by side, in place of the list (?rlCompare=a,b, the baseline first):
  the runs as chips, the training and held-out score with compare/'s headline change, then
  a row per scenario. compare/ sends no kind, so the kind and Add run's candidates come
  from page 1 of the runs read (shortcut: page 1 only, until compare/ sends them). Added
  runs keep the ids oldest first by that read's startedAt; runs/ is newest first, so a run
  off page 1 is older and sorts first.
*/
export default function RlCompareView({
  env,
  runIds,
  lockId,
  runsCanStart = false,
  onBack,
  onChangeRuns,
}) {
  const tooMany = runIds.length > RL_COMPARE_MAX;
  const compare = useCompare(env.id, runIds, {
    enabled: !tooMany,
    lockId,
  });
  const list = useTrainingRuns(env.id, { page: 1, lockId });
  const listed = list.data?.results ?? [];
  useOpenRunsRefresh(
    [
      rlTrainingKeys.compare(env.id, runIds, lockId),
      rlTrainingKeys.runs(env.id),
    ],
    listed.filter((run) => runIds.includes(run.id)),
    { runsCanStart },
  );
  const kind = listed.find((run) => runIds.includes(run.id))?.trains;
  const startedAt = (id) =>
    listed.find((run) => run.id === id)?.startedAt ?? "";
  const data = tooMany ? undefined : compare.data;

  const header = (
    <Stack direction="row" alignItems="center" spacing={1.5} minWidth={0}>
      <Button
        variant="outlined"
        size="small"
        onClick={onBack}
        startIcon={<Iconify icon="solar:alt-arrow-left-linear" width={14} />}
        sx={{ flexShrink: 0, color: "text.primary", borderColor: "divider" }}
      >
        {COPY.back}
      </Button>
      <Box
        sx={{ height: 20, width: "1px", bgcolor: "divider", flexShrink: 0 }}
      />
      <Box minWidth={0}>
        <Typography
          noWrap
          sx={{ typography: "m1", fontWeight: "fontWeightSemiBold" }}
        >
          {COPY.title}
        </Typography>
        {/* Holds its line while loading or failed, so nothing under it moves. */}
        <Typography
          sx={{ typography: "s2", color: "text.tertiary", minHeight: 16 }}
        >
          {data
            ? COPY.subtitle(RL_RUNS_COPY.kinds[kind], data.scenarios.length)
            : !tooMany &&
              !compare.isError && (
                <Skeleton
                  variant="text"
                  width={160}
                  sx={{ bgcolor: "divider" }}
                />
              )}
        </Typography>
      </Box>
    </Stack>
  );

  if (tooMany || (compare.isError && !data)) {
    return (
      <Stack spacing={2} data-testid="rl-compare-view">
        {header}
        <Box
          sx={{
            minHeight: SKELETON_HEIGHT,
            display: "flex",
            flexDirection: "column",
            justifyContent: "center",
          }}
        >
          {tooMany ? (
            <ErrorState title={COPY.tooMany} />
          ) : (
            <RlTabError
              title={COPY.loadError}
              error={compare.error}
              onRetry={() => compare.refetch()}
            />
          )}
        </Box>
      </Stack>
    );
  }

  // Ids come from the URL, not the shown answer, so a second add while the first loads keeps both.
  const candidates = listed.filter(
    (run) =>
      kind &&
      run.trains === kind &&
      run.kind !== "untagged" &&
      !runIds.includes(run.id),
  );

  return (
    <Stack spacing={2} data-testid="rl-compare-view">
      <Stack spacing={1}>
        {header}
        {data ? (
          <RlCompareChips
            runs={data.runs}
            showRewardVersions={data.rewardVersionsDiffer}
            candidates={candidates}
            removable={runIds.length > 2}
            full={runIds.length >= RL_COMPARE_MAX}
            onAdd={(id) =>
              onChangeRuns(
                [...runIds, id].sort((a, b) =>
                  startedAt(a).localeCompare(startedAt(b)),
                ),
              )
            }
            onRemove={(id) => onChangeRuns(runIds.filter((one) => one !== id))}
          />
        ) : (
          <RlCompareChipsSkeleton />
        )}
      </Stack>
      {/* The header's hairline, across the whole panel as in the design. */}
      <Box sx={{ borderBottom: 1, borderColor: "divider", mx: -2 }} />
      <RlCompareScores data={data} />
      {/* The scenario table in the design's frame. */}
      <Box
        sx={{
          border: 1,
          borderColor: "divider",
          borderRadius: "8px",
          overflow: "hidden",
          containerType: "inline-size",
          containerName: "rl-compare",
        }}
      >
        {data ? (
          <RlCompareTable
            runs={data.runs}
            counts={data.counts}
            comparable={
              data.headline.training.verdictReason !== "reward_versions_differ"
            }
            scenarios={data.scenarios}
          />
        ) : (
          <RlCompareTableSkeleton runs={runIds.length} />
        )}
      </Box>
    </Stack>
  );
}

RlCompareView.propTypes = {
  env: PropTypes.shape({ id: PropTypes.string.isRequired }).isRequired,
  // Two or more run ids, from ?rlCompare=.
  runIds: PropTypes.arrayOf(PropTypes.string).isRequired,
  lockId: PropTypes.string,
  runsCanStart: PropTypes.bool,
  onBack: PropTypes.func.isRequired,
  // The new set of ids after Add run or a chip's remove.
  onChangeRuns: PropTypes.func.isRequired,
};
