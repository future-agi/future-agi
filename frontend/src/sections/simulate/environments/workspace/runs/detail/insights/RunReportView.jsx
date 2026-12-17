import PropTypes from "prop-types";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Alert, Box, Button, Skeleton, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import Findings from "src/sections/projects/Insights/Findings";
import Highlights from "src/sections/projects/Insights/Highlights";
import {
  failedRunNext,
  insightsErrorMessage,
  runFailureReason,
} from "src/sections/projects/Insights/insightsApi";
import {
  formatCount,
  formatWhen,
} from "src/sections/projects/Insights/insightsFormat";
import { isRunActive } from "src/sections/projects/Insights/insightsLenses";
import {
  ErrorState,
  Legend,
  StackedBar,
} from "src/sections/projects/Insights/parts";
import {
  ReportProvider,
  useReportModel,
} from "src/sections/projects/Insights/reportContext";

import RunAskPanel from "./RunAskPanel";
import RunCategoryTable from "./RunCategoryTable";
import RunReadingProgress from "./RunReadingProgress";
import {
  runReportUnitsQuery,
  runReportUnitsUrl,
  useRunInsightsConfig,
  useRunReport,
  useRunReportUnits,
} from "./runInsightsApi";
import {
  briefOf,
  callIdsOf,
  reportSegments,
  scenarioKeysOf,
  templateOfReport,
} from "./runInsightsModel";
import { RUN_UNIT } from "./runInsightsSource";

/*
  One Insights report on a run: Observe's report, over trials. The category
  share, the findings (each with Improve agent and Debug), highlighted
  examples, every category, then questions about the report. Findings,
  Highlights and their citations are Observe's shared parts, fed through its
  report context with the run's own units route; a trial opens in the run's
  call drawer.
*/

function FailedReport({ run, onRunAgain, disabled }) {
  const next = failedRunNext(run);
  return (
    <Alert
      severity={next.stopped ? "info" : "error"}
      action={
        next.rerun ? (
          <Button
            variant="outlined"
            color="inherit"
            size="small"
            disabled={disabled}
            onClick={onRunAgain}
          >
            {next.rerun}
          </Button>
        ) : null
      }
    >
      <Typography sx={{ typography: "s1", fontWeight: 600 }}>
        This report failed
      </Typography>
      <Typography sx={{ typography: "s1" }}>{runFailureReason(run)}</Typography>
    </Alert>
  );
}
FailedReport.propTypes = {
  run: PropTypes.object.isRequired,
  onRunAgain: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
};

/** A finding's next steps, on the trials of its categories. */
function FindingActions({
  finding,
  units,
  byId,
  onImproveAgent,
  onDebugCalls,
}) {
  const callIds = callIdsOf(units, finding.categoryIds);
  if (!callIds.length || (!onImproveAgent && !onDebugCalls)) return null;
  const scenarioKeys = scenarioKeysOf(callIds, byId);
  const n = scenarioKeys.length || callIds.length;
  return (
    <Stack
      direction="row"
      useFlexGap
      flexWrap="wrap"
      justifyContent="flex-end"
      gap={0.75}
      sx={{ mt: 0.5 }}
    >
      {onImproveAgent && (
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={() =>
            onImproveAgent({ callIds, scenarioKeys, brief: briefOf(finding) })
          }
        >
          Improve agent
        </Button>
      )}
      {onDebugCalls && (
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={() => onDebugCalls(callIds)}
        >
          {n === 1 ? "Debug this scenario" : `Debug these ${n} scenarios`}
        </Button>
      )}
    </Stack>
  );
}
FindingActions.propTypes = {
  finding: PropTypes.object.isRequired,
  units: PropTypes.array.isRequired,
  byId: PropTypes.instanceOf(Map),
  onImproveAgent: PropTypes.func,
  onDebugCalls: PropTypes.func,
};

export default function RunReportView({
  configId,
  startedRunId = null,
  onStartedSeen,
  executionId,
  runLabel,
  calls,
  disabledReason = null,
  onRunAgain,
  onOpenCall,
  onShowCalls,
  onImproveAgent,
  onDebugCalls,
}) {
  const queryClient = useQueryClient();
  const configQuery = useRunInsightsConfig(executionId, configId);
  const config = configQuery.data;
  const runQuery = useRunReport(
    executionId,
    startedRunId || config?.latest_run?.id,
  );
  const run = runQuery.data;
  // The started run bridges the list's lag only: once the report names it as its latest, the
  // tab lets it go, so a newer run is not held back.
  const latestRunId = config?.latest_run?.id;
  useEffect(() => {
    if (startedRunId && latestRunId === startedRunId) onStartedSeen?.();
  }, [startedRunId, latestRunId, onStartedSeen]);
  const completed = run?.status === "completed";
  const model = useReportModel(config, completed ? run : null);
  const units = useRunReportUnits(executionId, run?.id, {
    enabled: completed,
  });
  const unitList = useMemo(() => units.data || [], [units.data]);

  const openExample = useCallback(
    (unitId) => onOpenCall(String(unitId)),
    [onOpenCall],
  );
  const open = useRef(true);
  useEffect(() => {
    open.current = true;
    return () => {
      open.current = false;
    };
  }, []);
  const [openFailed, setOpenFailed] = useState(false);
  // A category's trials, in the run's calls table. Said so when they can't be read, and left
  // alone once the report is closed.
  const openCategory = useCallback(
    async (categoryId) => {
      if (!run?.id) return;
      setOpenFailed(false);
      let all;
      try {
        all = await queryClient.ensureQueryData(
          runReportUnitsQuery(executionId, run.id),
        );
      } catch {
        if (open.current) setOpenFailed(true);
        return;
      }
      if (!open.current) return;
      const ids = callIdsOf(all || [], [categoryId]);
      if (ids.length) onShowCalls(ids);
    },
    [queryClient, executionId, run?.id, onShowCalls],
  );
  const context = useMemo(
    () => ({
      ...model,
      projectId: run?.project_id ?? null,
      runId: run?.id,
      // A citation reads its call through the run's route, not Observe's.
      unitsUrl: run?.id ? runReportUnitsUrl(executionId, run.id) : undefined,
      unit: RUN_UNIT,
      openCategory,
      openExample,
    }),
    [model, run?.project_id, run?.id, executionId, openCategory, openExample],
  );

  if (configQuery.isLoading)
    return (
      <Stack spacing={1.5} sx={{ maxWidth: 760 }}>
        <Skeleton variant="text" width={320} height={32} />
        <Skeleton variant="rounded" height={96} />
      </Stack>
    );
  if (configQuery.isError || !config)
    return (
      <ErrorState
        message={insightsErrorMessage(
          configQuery.error,
          "This report could not be loaded. It may have been deleted.",
        )}
        onRetry={() => configQuery.refetch()}
      />
    );

  const template = templateOfReport(config);
  const title = config.name || config.question;
  const runAgain = () => onRunAgain(config);

  if (!config.latest_run && !startedRunId)
    return (
      <Alert
        severity="info"
        action={
          <Button
            variant="outlined"
            color="inherit"
            size="small"
            disabled={Boolean(disabledReason)}
            onClick={runAgain}
          >
            Run it
          </Button>
        }
      >
        This report has not run yet.
      </Alert>
    );
  if (runQuery.isLoading)
    return <Skeleton variant="text" width="55%" height={36} />;
  if (runQuery.isError || !run)
    return (
      <ErrorState
        message={insightsErrorMessage(
          runQuery.error,
          "This report's run could not be loaded.",
        )}
        onRetry={() => runQuery.refetch()}
      />
    );
  if (isRunActive(run.status))
    return <RunReadingProgress title={title} run={run} runLabel={runLabel} />;
  if (run.status === "failed")
    return (
      <FailedReport
        run={run}
        onRunAgain={runAgain}
        disabled={Boolean(disabledReason)}
      />
    );

  const result = run.result || {};
  const analysed = result.totals?.count ?? run.analysed_count ?? 0;
  const sampled = result.sample_size ?? run.sample_size ?? analysed;
  const excluded = Number(result.excluded) || 0;
  const categoryCount = model.tree.length;
  const segments = reportSegments(model);
  const meta = [
    "Every finished trial",
    runLabel,
    `${formatCount(analysed)} of ${formatCount(sampled)} trials analysed`,
    formatWhen(run.finished_at || run.created_at),
  ].filter(Boolean);

  return (
    <ReportProvider value={context}>
      <Box sx={{ pb: 2 }}>
        <Stack direction="row" alignItems="flex-start" spacing={2}>
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography
              component="h2"
              sx={{ typography: "m1", fontWeight: 600 }}
            >
              {title}
            </Typography>
            <Typography
              sx={{
                typography: "s3",
                color: "text.tertiary",
                mt: 0.25,
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {meta.join(" · ")}
            </Typography>
          </Box>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={Boolean(disabledReason)}
            startIcon={<Iconify icon="solar:restart-linear" width={14} />}
            onClick={runAgain}
          >
            Run again
          </Button>
        </Stack>

        {openFailed && (
          <Alert severity="error" sx={{ mt: 2 }}>
            Those trials could not be loaded. Try again.
          </Alert>
        )}

        {!categoryCount ? (
          <Typography sx={{ typography: "s1", color: "text.secondary", mt: 3 }}>
            Nothing to group:{" "}
            {analysed
              ? "these trials share no pattern."
              : sampled
                ? `none of the ${formatCount(sampled)} trials fit this question.`
                : "no trials were read."}{" "}
            Try another template.
          </Typography>
        ) : (
          <Stack spacing={3} sx={{ mt: 2 }}>
            <Box
              component="section"
              aria-label="Category share"
              sx={{
                p: 1.5,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "8px",
                bgcolor: "background.paper",
              }}
            >
              <Typography sx={{ typography: "m3", fontWeight: 500, mb: 1 }}>
                Category share
              </Typography>
              <StackedBar
                segments={segments}
                height={8}
                onSegmentClick={openCategory}
              />
              <Box sx={{ mt: 1 }}>
                <Legend segments={segments} onClick={openCategory} dense />
              </Box>
            </Box>

            <Box>
              <Typography
                component="h3"
                sx={{ typography: "m1", fontWeight: 600 }}
              >
                {template.heading || config.question || title}
              </Typography>
              <Typography
                sx={{ typography: "s3", color: "text.tertiary", mb: 1 }}
              >
                {formatCount(analysed)} trials analysed · {categoryCount}{" "}
                {categoryCount === 1 ? "category" : "categories"}
                {excluded
                  ? ` · ${formatCount(excluded)} trials fit no category`
                  : ""}
                {" · "}what was seen, then the fix to try
              </Typography>
              <Findings
                summary={result.summary}
                renderActions={(finding) => (
                  <FindingActions
                    finding={finding}
                    units={unitList}
                    byId={calls?.byId}
                    onImproveAgent={disabledReason ? undefined : onImproveAgent}
                    onDebugCalls={disabledReason ? undefined : onDebugCalls}
                  />
                )}
              />
            </Box>

            <Highlights highlights={result.summary?.highlights} />
            <RunCategoryTable onOpenCategory={openCategory} />
          </Stack>
        )}

        {/* Keyed on the run: the panel keeps its thread in state, and a report whose latest
            run changes must not write the old run's turns under the new run. A report with no
            category has nothing to ask about; the server refuses every question on it. */}
        {categoryCount > 0 && (
          <RunAskPanel
            key={run.id}
            run={run}
            executionId={executionId}
            templateTitle={template.title}
            disabledReason={disabledReason}
          />
        )}
      </Box>
    </ReportProvider>
  );
}

RunReportView.propTypes = {
  configId: PropTypes.string.isRequired,
  startedRunId: PropTypes.string,
  // Called once the report's latest run is the started one.
  onStartedSeen: PropTypes.func,
  executionId: PropTypes.string.isRequired,
  runLabel: PropTypes.string.isRequired,
  calls: PropTypes.shape({ byId: PropTypes.instanceOf(Map) }),
  disabledReason: PropTypes.string,
  onRunAgain: PropTypes.func.isRequired,
  onOpenCall: PropTypes.func.isRequired,
  onShowCalls: PropTypes.func.isRequired,
  onImproveAgent: PropTypes.func,
  onDebugCalls: PropTypes.func,
};
