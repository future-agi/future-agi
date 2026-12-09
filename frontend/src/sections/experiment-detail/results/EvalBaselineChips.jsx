import React, { useLayoutEffect } from "react";
import PropTypes from "prop-types";
import { Button, Chip, Stack, ToggleButton, Typography } from "@mui/material";
import { useMutationState } from "@tanstack/react-query";
import CustomTooltip from "src/components/tooltip";
import Iconify from "src/components/iconify";
import { isSurfaceShown } from "src/launch/launchSwitch";
import { fmtCount } from "src/sections/common/format/fmt";
import { baselinePinKey } from "src/api/develop/baseline-pin-key";
import {
  isNoBaselineRefusal,
  pinReadCause,
  useEvalMovements,
} from "src/api/develop/eval-movement";
import {
  useDatasetRuns,
  useExperimentDetail,
  usePinBaseline,
} from "src/api/develop/runs";
import { movedEvaluators } from "./evalChipsModel";

const NO_PIN_LINE =
  "No dataset baseline is pinned, so eval movement isn't shown.";

/** `No eval moved against baseline #2` (the view's baseline, by label). */
const noMovementLine = (baselineLabel) =>
  baselineLabel
    ? `No eval moved against baseline ${baselineLabel}`
    : "No eval moved against the baseline";

// `#5` reads "run #5"; any other label is used as it is.
const runName = (label) => (/^#/.test(label) ? `run ${label}` : label);

/** The line naming the pinned run whose comparison read failed. */
function pinFailureLine(pinLabel, isNewPin) {
  const which = isNewPin ? "the new baseline" : "the pinned baseline";
  return pinLabel
    ? `Couldn't load the results for ${runName(pinLabel)}, ${which}.`
    : `Couldn't load the results for ${which}.`;
}

const chipSx = (color) => ({
  height: 24,
  px: 0.75,
  minWidth: 0,
  typography: "s2",
  fontWeight: 500,
  textTransform: "none",
  whiteSpace: "nowrap",
  fontVariantNumeric: "tabular-nums",
  color,
  borderColor: "divider",
  "&.Mui-selected": {
    color: "text.primary",
    bgcolor: "action.selected",
  },
});

const MovementChip = ({ evaluator, run, dir, active, onMovement }) => {
  const worse = dir === "regressed";
  const n = worse ? evaluator.worse : evaluator.better;
  if (!n) return null;
  const word = worse ? "worse" : "better";
  return (
    <CustomTooltip
      show
      size="small"
      placement="top"
      arrow
      title={`${fmtCount(n, "row")} ${word} on ${evaluator.name} for ${run.label}; click to show only these`}
    >
      <span>
        <ToggleButton
          value={`${evaluator.key}-${word}`}
          size="small"
          selected={active}
          onChange={() => onMovement(evaluator.key, run.run_id, dir)}
          data-testid={`eval-chip-${word}-${evaluator.key}-${run.run_id}`}
          aria-label={`${evaluator.name} ${word} on ${fmtCount(n, "row")} for ${run.label}`}
          sx={chipSx(worse ? "error.dark" : "success.dark")}
        >
          {worse ? "▼" : "▲"}
          {n}
        </ToggleButton>
      </span>
    </CustomTooltip>
  );
};

MovementChip.propTypes = {
  evaluator: PropTypes.object.isRequired,
  run: PropTypes.object.isRequired,
  dir: PropTypes.oneOf(["regressed", "improved"]).isRequired,
  active: PropTypes.bool,
  onMovement: PropTypes.func.isRequired,
};

const RunChips = ({
  result,
  run,
  baselineId,
  baselineLabel,
  metrics,
  pills,
  onMovement,
  pinLabel,
  isNewPin,
  retryHeld,
}) => {
  const { data, error, isError, isFetching, refetch } = result;
  const isOn = (metric, dir) =>
    (pills ?? []).some(
      (p) =>
        p?.type === "movement" &&
        p.metric === metric &&
        p.run === run.run_id &&
        p.dir === dir,
    );
  let body = null;
  if (isError) {
    if (isNoBaselineRefusal(error)) return null;
    // Stays until Retry or a new pin; no toast repeats it.
    body = (
      <Stack
        direction="row"
        alignItems="center"
        gap={1}
        role="alert"
        sx={{ flexWrap: "wrap", minWidth: 0 }}
      >
        <Typography typography="s2" color="error.dark">
          {pinFailureLine(pinLabel, isNewPin)}
        </Typography>
        <Typography typography="s2" color="text.secondary">
          {pinReadCause(error)}
        </Typography>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          disabled={isFetching || retryHeld}
          onClick={() => refetch()}
          sx={{ height: 24, minWidth: 0, typography: "s2" }}
        >
          Retry
        </Button>
      </Stack>
    );
  } else if (data && data.baseline_run_id !== baselineId) {
    // The read compares with the dataset's pinned baseline; the view picked
    // another one, so its counts would not be about the grid's comparison.
    body = (
      <Typography typography="s2" color="text.secondary">
        Evals are read against the pinned baseline, not this view&apos;s
        baseline
      </Typography>
    );
  } else if (data) {
    const moved = movedEvaluators(data, metrics);
    body = moved.length ? (
      moved.map((evaluator) => (
        <Stack
          key={evaluator.key}
          direction="row"
          alignItems="center"
          gap={0.5}
          data-testid={`eval-chip-${evaluator.key}-${run.run_id}`}
        >
          <Typography typography="s2" noWrap>
            {evaluator.name}
          </Typography>
          <MovementChip
            evaluator={evaluator}
            run={run}
            dir="regressed"
            active={isOn(evaluator.key, "regressed")}
            onMovement={onMovement}
          />
          <MovementChip
            evaluator={evaluator}
            run={run}
            dir="improved"
            active={isOn(evaluator.key, "improved")}
            onMovement={onMovement}
          />
        </Stack>
      ))
    ) : (
      <Typography typography="s2" color="text.secondary">
        {noMovementLine(baselineLabel)}
      </Typography>
    );
  }
  if (!body) return null;
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={1.5}
      sx={{ flexWrap: "wrap", minWidth: 0 }}
      data-testid={`eval-chips-${run.run_id}`}
    >
      <Typography typography="s2" color="text.secondary" noWrap>
        {run.label}
      </Typography>
      {body}
    </Stack>
  );
};

RunChips.propTypes = {
  result: PropTypes.object.isRequired,
  run: PropTypes.object.isRequired,
  baselineId: PropTypes.string.isRequired,
  baselineLabel: PropTypes.string,
  metrics: PropTypes.array,
  pills: PropTypes.array,
  onMovement: PropTypes.func.isRequired,
  pinLabel: PropTypes.string,
  isNewPin: PropTypes.bool,
  retryHeld: PropTypes.bool,
};

const ComparedRuns = ({
  datasetId: datasetIdProp,
  experimentId,
  runs,
  viewRuns,
  baselineId,
  metrics,
  pills,
  onMovement,
}) => {
  // Observe the Data tab's existing reads without starting either request.
  const { data: experiment, fetchStatus: detailFetchStatus } =
    useExperimentDetail(experimentId, { enabled: false });
  const datasetId = datasetIdProp ?? experiment?.dataset_id ?? null;
  const {
    data: datasetRuns,
    dataUpdatedAt: catalogUpdatedAt,
    fetchStatus: catalogFetchStatus,
  } = useDatasetRuns(datasetId, { enabled: false });
  // A disabled observer looks idle before the Data tab subscribes, both on
  // mount and when the detail read supplies the dataset ID. Recheck after
  // that commit before treating an idle read as absent or settled.
  const [subscribedDatasetId, setSubscribedDatasetId] = React.useState();
  React.useEffect(() => {
    setSubscribedDatasetId(datasetId);
  }, [datasetId]);

  const pinnedRunId = datasetRuns?.pinned_run_id;
  // A pin saved here is the current pin until the dataset's runs are read
  // again; only the tag follows it, the reads keep waiting for that read.
  const pinWrites = useMutationState({
    filters: { mutationKey: baselinePinKey(datasetId), status: "success" },
    select: (mutation) => ({
      id: mutation.mutationId,
      runId:
        typeof mutation.state.variables === "string"
          ? mutation.state.variables
          : null,
      label: mutation.state.data?.data?.result?.label,
    }),
  });
  const lastWrite = pinWrites[pinWrites.length - 1];
  const writeSeen = React.useRef({ id: lastWrite?.id, catalogAt: NaN });
  if (lastWrite && writeSeen.current.id !== lastWrite.id) {
    writeSeen.current = { id: lastWrite.id, catalogAt: catalogUpdatedAt };
  }
  const currentPin =
    lastWrite && writeSeen.current.catalogAt === catalogUpdatedAt
      ? lastWrite.runId
      : pinnedRunId;
  // The first pin this view showed; a later one is "the new baseline".
  const firstPin = React.useRef();
  if (firstPin.current === undefined && currentPin !== undefined) {
    firstPin.current = currentPin;
  }
  // The run's label from any list here, else the pin's own answer, else
  // its ID (as runLabel does), so a pin is always named.
  const labelOf = (runId) =>
    [
      ...(viewRuns ?? []),
      ...(datasetRuns?.results ?? []),
      ...(experiment?.runs ?? []),
    ].find((run) => run?.run_id === runId)?.label ||
    pinWrites.find((write) => write.runId === runId && write.label)?.label ||
    runId;
  const noPin = pinnedRunId === null || pinnedRunId === "";
  const skipMovement =
    noPin ||
    subscribedDatasetId !== datasetId ||
    (!experiment && detailFetchStatus !== "idle") ||
    (!datasetRuns && catalogFetchStatus !== "idle");
  const pinLabel = currentPin ? labelOf(currentPin) : undefined;
  const baselineLabel = labelOf(baselineId);
  // The no-pin line pins the view's baseline in one click, the same write
  // as the Baseline picker's `Pin #2 as dataset baseline`.
  const pin = usePinBaseline(datasetId);
  const canPinView =
    Boolean(datasetId) &&
    currentPin !== baselineId &&
    isSurfaceShown("exp.results.matrix");
  const showPin = Boolean(currentPin) && currentPin !== baselineId;
  const runsToRead = skipMovement
    ? []
    : runs.filter((run) => run.run_id !== pinnedRunId);
  // Keep cached chips visible, but don't read using a pin that may change.
  const comparisons = useEvalMovements(
    experimentId,
    runsToRead.map((run) => run.run_id),
    { datasetId, pinnedRunId, enabled: catalogFetchStatus !== "fetching" },
  );
  return (
    <Stack gap={0.5} data-testid="eval-baseline-chips">
      {(noPin ||
        comparisons.some(
          (result) => result?.isError && isNoBaselineRefusal(result.error),
        )) && (
        <Stack
          direction="row"
          alignItems="center"
          gap={1}
          sx={{ flexWrap: "wrap", minWidth: 0 }}
          data-testid="eval-no-pin-line"
        >
          <Typography typography="s2" color="text.secondary">
            {NO_PIN_LINE}
          </Typography>
          {canPinView && (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={pin.isPending}
              onClick={() => pin.mutate(baselineId)}
              startIcon={<Iconify icon="mdi:pin-outline" width={14} />}
              sx={{ height: 24, minWidth: 0, typography: "s2" }}
            >
              {`Pin ${baselineLabel} as dataset baseline`}
            </Button>
          )}
        </Stack>
      )}
      {showPin && (
        <Stack
          direction="row"
          alignItems="center"
          gap={0.75}
          data-testid="eval-pinned-baseline"
        >
          <Chip
            size="small"
            variant="outlined"
            label="Baseline"
            data-testid={`eval-baseline-tag-${currentPin}`}
            sx={{ height: 20, typography: "s2" }}
          />
          <Typography typography="s2" color="text.secondary">
            {pinLabel} is the pinned dataset baseline
          </Typography>
        </Stack>
      )}
      {comparisons.map(
        (result, i) =>
          result && (
            <RunChips
              key={runsToRead[i].run_id}
              result={result}
              run={runsToRead[i]}
              baselineId={baselineId}
              baselineLabel={baselineLabel}
              metrics={metrics}
              pills={pills}
              onMovement={onMovement}
              pinLabel={pinnedRunId ? labelOf(pinnedRunId) : undefined}
              isNewPin={
                firstPin.current !== undefined &&
                pinnedRunId !== firstPin.current
              }
              retryHeld={catalogFetchStatus === "fetching"}
            />
          ),
      )}
    </Stack>
  );
};

/**
 * Under the toolbar's Show line: one row per compared run. A movement chip
 * filters the grid to rows where its evaluator got worse or better.
 */
const EvalBaselineChips = ({
  experimentId,
  runs,
  baselineId,
  onEligibleRunsChange,
  ...props
}) => {
  const compared =
    !experimentId || !baselineId || baselineId === "none"
      ? []
      : (runs ?? []).filter(
          (r) => r.run_id && r.run_id !== baselineId && !r.not_found,
        );
  // The drawer watches this view's roster, not a separate movement reader.
  const eligible = compared.map((run) => run.run_id).join(",");
  useLayoutEffect(() => {
    onEligibleRunsChange?.(experimentId, baselineId, eligible);
    return () => onEligibleRunsChange?.(experimentId, baselineId, "");
  }, [onEligibleRunsChange, experimentId, baselineId, eligible]);
  if (!compared.length) return null;
  return (
    <ComparedRuns
      experimentId={experimentId}
      runs={compared}
      viewRuns={runs}
      baselineId={baselineId}
      {...props}
    />
  );
};

EvalBaselineChips.propTypes = {
  datasetId: PropTypes.string,
  onEligibleRunsChange: PropTypes.func,
  experimentId: PropTypes.string,
  runs: PropTypes.array,
  baselineId: PropTypes.string,
  metrics: PropTypes.array,
  pills: PropTypes.array,
  onMovement: PropTypes.func.isRequired,
};

ComparedRuns.propTypes = {
  ...EvalBaselineChips.propTypes,
  viewRuns: PropTypes.array,
};

export default EvalBaselineChips;
