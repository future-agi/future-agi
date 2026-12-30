import PropTypes from "prop-types";
import { Suspense, lazy, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { Box, Typography } from "@mui/material";

import { paths } from "src/routes/paths";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import CapabilityGate from "src/components/capability-gate";
import {
  useRunDetail,
  useOptimizationRuns,
} from "src/api/simulate-environments/runDetail";
import { countsWholeRun } from "src/api/simulate-environments/runCalls";
import { useExportRunResults } from "src/api/simulate-environments/exportRun";

import useSimulationAccess from "../../../hooks/useSimulationAccess";
import RunTraceTable from "./trace/RunTraceTable";
import RunCostDrawer from "./RunCostDrawer";
import StoppedAtLimitBanner from "./StoppedAtLimitBanner";
import TestRepairedBanner from "./TestRepairedBanner";
import { useRunEvalActions } from "./useRunEvalActions";
import LaunchOptimizationDrawer from "./fixmyagent/LaunchOptimizationDrawer";
import { useSelfImprovementOpen } from "./fixmyagent/selfImprovement";
import LiveRunGroupBar from "./live/LiveRunGroupBar";
import RunAnalytics from "./RunAnalytics";
import RunReport from "./RunReport";
import GraderAgreementPanel from "./calibration/GraderAgreementPanel";
import { REVIEWABLE_RUN_STATUSES } from "src/api/simulate-environments/runCalibration";
import RunLogsTab from "./RunLogsTab";
import useCallListNavigation from "./useCallListNavigation";
import useOpenCallParam from "./useOpenCallParam";
import EvaluateTab from "./evaluate/EvaluateTab";
import RunInsightsTab from "./insights/RunInsightsTab";
const LiveRunView = lazy(() => import("./live/LiveRunView"));
import { LIVE_RUN_VIEW_MODE } from "./live/runCost.constants";
import { useLiveToResultsHandoff } from "./live/useLiveToResultsHandoff";
import BenchmarkExtraEvalsNote from "./page/BenchmarkExtraEvalsNote";
import BenchmarkRunOfficialScore from "./page/BenchmarkRunOfficialScore";
import LiveResultsHeader from "./page/LiveResultsHeader";
import LiveRunViewFallback from "./page/LiveRunViewFallback";
import RunCallDrawer from "./page/RunCallDrawer";
import RunEvalDrawers from "./page/RunEvalDrawers";
import RunFixDrawers from "./page/RunFixDrawers";
import RunHeader from "./page/RunHeader";
import RunHeaderActions from "./page/RunHeaderActions";
import RunMoreMenu from "./page/RunMoreMenu";
import RunNotices from "./page/RunNotices";
import RunTabs from "./page/RunTabs";
import RunTrialsTab from "./page/RunTrialsTab";
import { runLabelOf } from "./page/runPageRules";
import { useMatchedLiveRun } from "./page/useMatchedLiveRun";
import { useRefreshOnRunFinish } from "./page/useRefreshOnRunFinish";
import { useRerunCalls } from "./page/useRerunCalls";
import { useResultsReliability } from "./page/useResultsReliability";
import { useRunFix } from "./page/useRunFix";
import { useRunTab } from "./page/useRunTab";
import { useTabHandoffs } from "./page/useTabHandoffs";

/**
 * The designer-style run/execution detail page.
 *
 * Replaces the reused product `TestRunDetailView` at
 * `environments/:envId/runs/:testId/:executionId`. Phase 1 ports the designer's
 * `RunResults` chrome — the identity header and tab strip — over real run-level
 * data (`useRunDetail`).
 */
export default function RunDetail({
  env,
  envState,
  backed = false,
  testId,
  executionId,
  onStartRun,
  trialsInPlan = false,
  runStarting = false,
  creditBanner = null,
  liveSlots = null,
}) {
  const navigate = useNavigate();
  const location = useLocation();
  // The past self-improvement (optimization) runs for this execution — REAL,
  // scoped by test_execution_id. The Trials tab only appears once at least one
  // exists, so a run that was never optimized doesn't carry an empty tab.
  const { runs: optimizationRuns, isLoading: optimizationsLoading } =
    useOptimizationRuns(executionId);
  const hasTrials = optimizationRuns.length > 0;
  const selfImprovementOpen = useSelfImprovementOpen();
  const showReportTab = Boolean(env?.composition || env?.benchmarkRelease);
  const { tab, setTab, showTrials } = useRunTab({
    hasTrials,
    optimizationsLoading,
    selfImprovementOpen,
    backed,
    showReportTab,
  });
  const { tableHandoff, openCallsWith, askFor, askCalls, clearAskFor } =
    useTabHandoffs(setTab);
  const [addingEvals, setAddingEvals] = useState(false);
  // The calls table's failed load. On "Test runs" a table counting the whole
  // run feeds the header, so the header's own read is off and can't fail.
  const [callsError, setCallsError] = useState(null);
  const [allEvalsOpen, setAllEvalsOpen] = useState(false);
  // Bumped on each open so the drawer's list starts unticked.
  const [allEvalsKey, setAllEvalsKey] = useState(0);
  // The exact query the trace table reads, or null when it isn't mounted.
  const [tableQuery, setTableQuery] = useState(null);
  // The open call, where it was opened from ("table", "analytics" or "link")
  // and, after a prev/next step, the table page it sits on so the table can
  // follow. Mirrored in `?rowId=`.
  const { allowed: liveViewAllowed } = useFeatureAllowed(
    CAPABILITY.SIMULATE_LIVE_VIEW,
  );
  const openCallParam = useOpenCallParam({
    executionId,
    tableQuery,
    tableShown: tab === "tasks",
    liveViewEnabled: liveViewAllowed,
  });
  const { openCall, showCall, openById } = openCallParam;
  const [costDrawerOpen, setCostDrawerOpen] = useState(false);
  const [launching, setLaunching] = useState(false);
  const exportRun = useExportRunResults(executionId);
  const {
    matchedLiveRun,
    matchedLiveTrials,
    matchedLiveRunState,
    isStaleLiveRun,
    isLiveRunTerminal,
    liveSnapshotActive,
    liveSnapshotPending,
  } = useMatchedLiveRun(executionId, { liveViewAllowed });
  const liveGroup =
    matchedLiveRun?.group ??
    (location.state?.groupId
      ? {
          id: location.state.groupId,
          member_count: location.state.memberCount ?? 0,
          position: null,
        }
      : null);
  const liveGroupBar =
    liveViewAllowed && liveGroup?.id ? (
      <LiveRunGroupBar
        group={liveGroup}
        currentExecutionId={executionId}
        currentEnvironmentId={env?.id}
        currentRunCounts={matchedLiveRun?.counts ?? null}
        currentRunStatus={matchedLiveRun?.status ?? null}
      />
    ) : null;
  const {
    identity,
    stats,
    liveWebMetrics,
    hasStepTrajectories,
    error: runError,
  } = useRunDetail(testId, executionId, {
    envName: env?.name,
    // A filter that narrows the table's counts would hide the rest of the
    // run's grading, so the header then reads the run itself.
    callsShown:
      (tab === "tasks" && countsWholeRun(tableQuery)) || liveSnapshotActive,
  });
  // Until the run's first summary arrives the header knows nothing about it, so
  // it holds placeholders rather than a made-up title ("Run complete") and
  // zero counts that then swap for the real run. A failed load, from either
  // read, ends the wait.
  const runPending = !identity && !runError && !callsError;
  const callNav = useCallListNavigation({
    executionId,
    openCall,
    tableQuery,
    live: identity?.status === "running",
    liveViewEnabled: liveViewAllowed,
    onStep: showCall,
  });
  // The All Evaluations drawer and the table's eval column menus share one
  // edit form, one confirm and one re-run request, so a re-run sent from
  // either holds both.
  const evalRun = useRunEvalActions({ envId: env?.id, executionId });
  const access = useSimulationAccess();
  const queryClient = useQueryClient();

  const executionStatus = identity?.executionStatus ?? null;
  // A finished run's grader verdicts can be reviewed and calibrated.
  const reviewable = REVIEWABLE_RUN_STATUSES.has(executionStatus);
  const scoringPending = identity?.scoringPending === true;
  useRefreshOnRunFinish({
    executionId,
    executionStatus,
    scoringPending,
    liveSnapshotActive,
    isLiveRunTerminal,
  });

  // A fix's check run is not one of the user's runs: it has no run number, and
  // only the fix acts on it, so it offers no Stop, Re-run or Debug failures.
  const fixRun = identity?.fixRun ?? null;
  const liveHandoff = useLiveToResultsHandoff({
    executionId,
    run: matchedLiveRun,
    trials: matchedLiveTrials,
  });
  const isRegrading = executionStatus === "evaluating";
  const showLiveResultsHeader = Boolean(
    liveViewAllowed &&
      backed &&
      !fixRun &&
      matchedLiveRun &&
      liveHandoff.viewMode === LIVE_RUN_VIEW_MODE.RESULTS &&
      !isRegrading,
  );
  // A live run has no final results yet, so its header actions wait for it to
  // finish. Stop simulation is the exception and stays in its own control.
  const live =
    identity?.status === "running" || identity?.status === "cancelling";
  const rerunCalls = useRerunCalls({
    executionId,
    identity,
    live,
    canRun: access.canRun,
    runStarting,
    onStartRun,
  });
  const reliability = useResultsReliability(executionId, {
    showLiveResultsHeader,
    runLoaded: !!identity,
    live,
    runPending,
  });
  const showLiveView =
    liveSnapshotActive ||
    (liveSnapshotPending && (!identity || live || isStaleLiveRun));
  // Why the person can't ask about this run: the Evaluate tab and the table's
  // "Ask a question" give the same reason.
  const askDisabledReason = !access.canRun
    ? "You don't have permission to ask about this run."
    : live
      ? "Wait for this run to finish before asking about its trials."
      : null;
  const hasBenchmarkReport = Boolean(env?.benchmarkRelease);
  const isBenchmark = Boolean(env?.benchmarkRelease?.isLocked);
  const fix = useRunFix({
    env,
    executionId,
    identity,
    stats,
    live,
    runPending,
    canRun: access.canRun,
  });
  const runCost = identity?.cost ?? null;
  const showRunCost = Boolean(
    runCost && runCost.reason !== "billing_off" && !fixRun,
  );
  const harnessJobId = location.state?.harnessJobId ?? null;

  // A check run opened from a fix carries the fix page as its way back; it is
  // not in the Runs list, so Back would otherwise land somewhere without it.
  const back = () =>
    navigate(
      location.state?.backTo ??
        paths.dashboard.simulate.environments.workspaceTab(env.id, "runs"),
    );

  const openAllEvals = () => {
    setAllEvalsKey((k) => k + 1);
    setAllEvalsOpen(true);
  };

  if (showLiveView) {
    return (
      <Suspense fallback={<LiveRunViewFallback />}>
        <LiveRunView
          key={executionId}
          env={env}
          executionId={executionId}
          liveRun={matchedLiveRunState}
          onBack={back}
          creditBanner={creditBanner}
          groupBarSlot={liveGroupBar}
          {...liveSlots}
        />
      </Suspense>
    );
  }

  const headerActions = (
    <RunHeaderActions
      env={env}
      backed={backed}
      executionId={executionId}
      identity={identity}
      stats={stats}
      live={live}
      liveViewAllowed={liveViewAllowed}
      liveCounts={matchedLiveRun?.counts ?? null}
      runStarting={runStarting}
      onStartRun={onStartRun}
      onRunEvals={backed ? openAllEvals : () => setAddingEvals(true)}
      moreMenu={
        <RunMoreMenu
          executionId={executionId}
          exportRun={exportRun}
          query={tableQuery}
          hasStepTrajectories={hasStepTrajectories === true}
          live={live}
          mark={
            !fixRun && executionStatus === "completed"
              ? identity?.mark
              : undefined
          }
          onCodingAgent={fix.canOfferCodingAgent ? fix.openBrief : undefined}
        />
      }
      fix={fix}
    />
  );

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        minHeight: 0,
      }}
    >
      {showLiveResultsHeader ? (
        <LiveResultsHeader
          env={env}
          executionId={executionId}
          identity={identity}
          live={live}
          matchedLiveRun={matchedLiveRun}
          matchedLiveTrials={matchedLiveTrials}
          reliability={reliability}
          onBack={back}
          actions={headerActions}
        />
      ) : (
        <RunHeader
          env={env}
          executionId={executionId}
          identity={identity}
          stats={stats}
          live={live}
          runPending={runPending}
          liveViewAllowed={liveViewAllowed}
          liveWebMetrics={liveWebMetrics}
          cost={showRunCost ? runCost : null}
          onOpenCost={() => setCostDrawerOpen(true)}
          onBack={back}
          actions={headerActions}
        />
      )}
      {fix.showDebugBlockedReason && (
        <Typography
          id={fix.debugBlockedReasonId}
          variant="caption"
          color="text.secondary"
          sx={{ display: "block", textAlign: "right", mt: -1, mb: 1.5 }}
        >
          {fix.debugBlocked}
        </Typography>
      )}
      {creditBanner}

      {!fixRun && (
        <StoppedAtLimitBanner
          executionId={executionId}
          cost={runCost}
          live={live}
          resumable={Boolean(identity?.resume?.resumable)}
        />
      )}

      {backed && !fixRun && (
        <TestRepairedBanner
          envId={env?.id}
          executionId={executionId}
          regradeAvailable={identity?.regradeAvailable}
          canRegrade={executionStatus === "completed"}
        />
      )}

      <RunNotices
        identity={identity}
        live={live}
        liveViewAllowed={liveViewAllowed}
        matchedLiveRun={matchedLiveRun}
      />

      {liveGroupBar}

      <Box
        data-testid="run-detail-scroll"
        sx={{ flex: 1, minHeight: 0, overflow: "auto" }}
      >
        {/* The tabs sit close under the header's divider; 16px above them
            read as an empty band. */}
        <Box
          sx={{
            px: 2,
            // Clear the fixed bottom-right floating assistant and launcher at scroll end.
            pb: tab === "logs" ? 2 : 16,
            pt: 0.5,
            // Logs scroll inside their list, which takes the height left below the tabs.
            ...(tab === "logs" && {
              height: "100%",
              display: "flex",
              flexDirection: "column",
            }),
          }}
        >
          {hasBenchmarkReport && (
            <BenchmarkRunOfficialScore
              envId={env?.id}
              executionId={executionId}
              live={live}
              release={env?.benchmarkRelease}
            />
          )}
          <RunTabs
            tab={tab}
            onChange={setTab}
            resultsLabel={
              showLiveResultsHeader
                ? `Results (${liveHandoff.summary.evaluated})`
                : identity
                  ? `Test runs (${stats.total})`
                  : "Test runs"
            }
            showTrials={showTrials}
            trialsCount={optimizationRuns.length}
            selfImprovementOpen={selfImprovementOpen}
            backed={backed}
            showReportTab={showReportTab}
          />

          {tab === "tasks" && (
            <>
              {hasBenchmarkReport && <BenchmarkExtraEvalsNote />}
              <RunTraceTable
                key={tableHandoff.seq}
                executionId={executionId}
                liveViewEnabled={liveViewAllowed}
                finishedOnly={
                  showLiveResultsHeader && liveHandoff.summary.unfinished > 0
                }
                liveTrials={showLiveResultsHeader ? matchedLiveTrials : null}
                finishedCount={
                  showLiveResultsHeader ? liveHandoff.summary.evaluated : null
                }
                isBenchmark={isBenchmark}
                onOpenCall={(task) =>
                  showCall({ task, source: "table", page: null })
                }
                onQueryChange={setTableQuery}
                activeCallId={openCall?.task.id ?? null}
                activePage={openCall?.page ?? null}
                // Same gating as the All Evaluations drawer below; a client-only
                // env has no server evals to act on.
                evalActions={
                  backed
                    ? {
                        runTestId: testId,
                        canRun: executionStatus === "completed",
                        grading: executionStatus === "evaluating",
                        rerunPending: evalRun.isPending,
                        onRerun: evalRun.requestRerun,
                        onEdit: evalRun.requestEdit,
                      }
                    : null
                }
                initialFilters={tableHandoff.filters}
                onRerunScenarios={rerunCalls.onRerunScenarios}
                onRerunInRun={rerunCalls.onRerunInRun}
                onRerunEvalsInRun={rerunCalls.onRerunEvalsInRun}
                onAskCalls={backed && !fixRun ? askCalls : null}
                askDisabledReason={askDisabledReason}
                onLoadErrorChange={setCallsError}
                runTrials={identity?.trials || 1}
                trialsInPlan={trialsInPlan}
                rerunDisabledReason={rerunCalls.rerunDisabledReason}
              />
            </>
          )}

          {tab === "trials" && showTrials && (
            <RunTrialsTab
              testId={testId}
              executionId={executionId}
              runs={optimizationRuns}
              isLoading={optimizationsLoading}
              onLaunch={() => setLaunching(true)}
            />
          )}

          {tab === "analytics" && (
            <RunAnalytics
              executionId={executionId}
              onOpenCall={(task) =>
                showCall({ task, source: "analytics", page: null })
              }
              onOpenCalls={openCallsWith}
            />
          )}
          {tab === "analytics" && (
            <GraderAgreementPanel
              executionId={executionId}
              reviewable={reviewable}
            />
          )}

          {/* Questions asked of this run's saved calls. No licence check
              here: the server's check says why an ask can't run, and the
              tab shows its message. Mounted only while open, so its reads
              wait for it. */}
          {tab === "evaluate" && backed && (
            <EvaluateTab
              executionId={executionId}
              runLabel={runLabelOf(identity)}
              disabledReason={askDisabledReason}
              canStop={!!access.canRun}
              onOpenCall={(callId) => openById(callId)}
              askFor={askFor}
              onAskCallsUsed={clearAskFor}
            />
          )}

          {/* Reports on this run's saved calls, as Observe's Insights. A
              licensed feature, as on Observe: without it the tab shows the
              upgrade gate. Mounted only while open, so its reads wait for it.
              A finding's Improve agent opens the Launch fix dialog on the
              finding's scenarios, the finding as its opening note. */}
          {tab === "insights" && backed && (
            <CapabilityGate feature={CAPABILITY.INSIGHTS} label="Insights">
              <RunInsightsTab
                executionId={executionId}
                runLabel={runLabelOf(identity)}
                disabledReason={
                  !access.canRun
                    ? "You don't have permission to run reports on this run."
                    : live
                      ? "Wait for this run to finish before reporting on its trials."
                      : null
                }
                onOpenCall={(callId) => openById(callId)}
                onShowCalls={(callIds) =>
                  openCallsWith({ callExecutionId: callIds })
                }
                onImproveAgent={
                  fix.canOfferEpoch && access.canRun
                    ? fix.launchFromFinding
                    : undefined
                }
              />
            </CapabilityGate>
          )}

          {tab === "report" && showReportTab && (
            <RunReport env={env} executionId={executionId} live={live} />
          )}

          {tab === "logs" && (
            <RunLogsTab
              executionId={executionId}
              isRunning={live}
              tasks={callNav.rows}
              onOpenTrial={(trialId) => {
                const row = callNav.rows.find((x) => x.id === trialId);
                if (row) {
                  showCall({ task: row, source: "table", page: null });
                } else if (trialId) {
                  openById(trialId, null);
                }
              }}
            />
          )}
        </Box>
      </Box>

      <RunEvalDrawers
        env={env}
        envState={envState}
        backed={backed}
        testId={testId}
        executionId={executionId}
        executionStatus={executionStatus}
        evalRun={evalRun}
        allEvalsOpen={allEvalsOpen}
        allEvalsKey={allEvalsKey}
        onCloseAllEvals={() => setAllEvalsOpen(false)}
        addingEvals={addingEvals}
        onAddingEvalsChange={setAddingEvals}
      />

      {showRunCost && (
        <RunCostDrawer
          open={costDrawerOpen}
          onClose={() => setCostDrawerOpen(false)}
          executionId={executionId}
          runLabel={runLabelOf(identity)}
          summary={runCost}
          harnessJobId={harnessJobId}
          live={live}
        />
      )}

      <RunCallDrawer
        executionId={executionId}
        backed={backed}
        identity={identity}
        stats={stats}
        live={live}
        reviewable={reviewable}
        openCallParam={openCallParam}
        callNav={callNav}
      />

      <RunFixDrawers
        fix={fix}
        env={env}
        backed={backed}
        executionId={executionId}
        identity={identity}
        stats={stats}
        onOpenCallsWith={openCallsWith}
      />

      <LaunchOptimizationDrawer
        open={launching}
        onClose={() => setLaunching(false)}
        onLaunched={() => {
          queryClient.invalidateQueries({
            queryKey: ["agent-optimization-runs", executionId],
          });
          // Land on the run just started — the tab appears once the list refetches.
          setTab("trials");
        }}
      />
    </Box>
  );
}

RunDetail.propTypes = {
  env: PropTypes.shape({
    id: PropTypes.string,
    name: PropTypes.string,
    agentMode: PropTypes.string,
    source: PropTypes.shape({
      kind: PropTypes.string,
    }),
    platform: PropTypes.shape({
      runTestId: PropTypes.string,
      testExecutionId: PropTypes.string,
    }),
    // Present on a composition: its runs have a report (environment-releases.md §7.7).
    composition: PropTypes.object,
    // Present on a locked public benchmark release (T26).
    benchmarkRelease: PropTypes.object,
    testSubject: PropTypes.oneOfType([
      PropTypes.string,
      PropTypes.shape({ name: PropTypes.string }),
    ]),
  }).isRequired,
  // Client store state — only read for a non-backed env, to drive the
  // fixture-only `AddEvalsDrawer` fallback the same way it always has.
  envState: PropTypes.shape({
    evals: PropTypes.array,
  }),
  // Whether this environment has a real backend (`source === "harness"`,
  // computed once by EnvironmentWorkspace and threaded down through the same
  // Outlet-context route `envState` already takes). Gates which "Add evals"
  // drawer renders: the real API picker for a backed env, the client-store
  // picker otherwise.
  backed: PropTypes.bool,
  testId: PropTypes.string,
  executionId: PropTypes.string,
  onStartRun: PropTypes.func,
  // A new simulation opens the run plan, which sets its trials.
  trialsInPlan: PropTypes.bool,
  // A run start is in flight; the table's Re-run waits for it.
  runStarting: PropTypes.bool,
  creditBanner: PropTypes.node,
  liveSlots: PropTypes.object,
};
