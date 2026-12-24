import PropTypes from "prop-types";
import { Suspense, lazy, useEffect, useId, useRef, useState } from "react";
import { enqueueSnackbar } from "notistack";
import { useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { alpha } from "@mui/material/styles";
import {
  Alert,
  Box,
  ButtonBase,
  Chip,
  CircularProgress,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Stack,
  Typography,
  Button,
  IconButton,
  Link,
  Skeleton,
  Tab,
  Tooltip,
} from "@mui/material";

import Iconify from "src/components/iconify";
import { CustomTabs } from "src/components/tabs/tabs";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { fToNow } from "src/utils/format-time";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import CapabilityGate from "src/components/capability-gate";
import {
  useDebugAnalysis,
  useRunDetail,
  useOptimizationRuns,
} from "src/api/simulate-environments/runDetail";
import {
  countsWholeRun,
  runSummaryKey,
} from "src/api/simulate-environments/runCalls";
import {
  exportRunResults,
  useRunReliability,
} from "src/api/simulate-environments/runAnalytics";
import {
  callDetailKeyPrefix,
  compareRunsKeyPrefix,
  runAnalyticsKey,
  runResultsKey,
} from "src/api/simulate-environments/runEvals";
import {
  useRerunCallsInRun,
  useRerunEvalsInRun,
  useResumeRun,
} from "src/api/simulate-environments/rerunScenarios";
import {
  liveRunKey,
  liveRunTrialsKeyPrefix,
  useLiveRun,
} from "src/api/simulate-environments/liveRun";
import { isTerminalLiveRunStatus } from "src/api/simulate-environments/liveRun.constants";
import {
  formatCreditLimit,
  formatRunCreditsWithUnit,
  parseCredits,
  runCostKey,
} from "src/api/simulate-environments/runCost";

import SectionCard from "../../../components/SectionCard";
import ViewerLock from "../../../components/ViewerLock";
import useSimulationAccess from "../../../hooks/useSimulationAccess";
import {
  WORKSPACE_COPY,
  lockedVersionSplitInline,
} from "../../workspace.constants";
import StatusChip from "../StatusChip";
import { kpisQueryOptions } from "src/hooks/useKpis";
import {
  ACTIVE_EXECUTION_STATUSES,
  formatQueuePosition,
  formatWaitDuration,
  runColorValue,
  waitingCapacityLabel,
} from "../runs.constants";
import { stopLiveLineOf, stopNoteOf, stopTipOf } from "../runStop";
import StopRunControl from "../StopRunControl";
import AgentDiffersTag from "../../run/AgentDiffersTag";
import AddEvaluationDrawer from "../../evals/AddEvaluationDrawer";
import AddEvalsDrawer from "../../evals/AddEvalsDrawer";
import RunTraceTable from "./trace/RunTraceTable";
import CallDrawer from "./CallDrawer";
import AllEvaluationsDrawer from "./AllEvaluationsDrawer";
import RunCostDrawer from "./RunCostDrawer";
import RunEvalDialogs from "./RunEvalDialogs";
import StoppedAtLimitBanner from "./StoppedAtLimitBanner";
import TestRepairedBanner from "./TestRepairedBanner";
import { debugFailuresTooltip } from "./debugCostTooltip";
import { useRunEvalActions } from "./useRunEvalActions";
import FixMyAgentDrawer from "./fixmyagent/FixMyAgentDrawer";
import OptimizationRunsList from "./fixmyagent/OptimizationRunsList";
import LaunchOptimizationDrawer from "./fixmyagent/LaunchOptimizationDrawer";
import LaunchFixDialog from "../../improvements/LaunchFixDialog";
import {
  epochTargets,
  epochTargetsNote,
  useFixLaunchOptions,
} from "src/api/simulate-environments/fixRuns";
import BetaChip from "./fixmyagent/BetaChip";
import CodingAgentBriefDrawer from "./fixmyagent/CodingAgentBriefDrawer";
import { FIX_WITH_CODING_AGENT_HINT } from "./fixmyagent/codingAgentBrief";
import FixWithCodingAgentButton from "./fixmyagent/FixWithCodingAgentButton";
import { useCodingAgentAttemptsEnabled } from "src/api/simulate-environments/codingAgent";
import { useHarnessRunReport } from "src/api/harness/releases";
import { useSelfImprovementOpen } from "./fixmyagent/selfImprovement";
import { isCodeSource } from "../../overview/agentLine";
import { formatAgentVersionLabel } from "../agentVersionLabel";
import LiveRunGroupBar from "./live/LiveRunGroupBar";
import RunAnalytics from "./RunAnalytics";
import ReliabilityHeadline from "./ReliabilityHeadline";
import RunAgainMenu from "./RunAgainMenu";
import RunReport from "./RunReport";
import GraderAgreementPanel from "./calibration/GraderAgreementPanel";
import { REVIEWABLE_RUN_STATUSES } from "src/api/simulate-environments/runCalibration";
import RunLogsTab from "./RunLogsTab";
import OfficialBenchmarkScoreCard from "./OfficialBenchmarkScoreCard";
import {
  BENCHMARK_COPY,
  isUnconnectedBenchmarkEnv,
} from "../../../benchmarks/benchmarkCopy";
import useCallListNavigation from "./useCallListNavigation";
import { trialsOf } from "./trialsOf";
import useOpenCallParam from "./useOpenCallParam";
import EvaluateTab from "./evaluate/EvaluateTab";
import RunInsightsTab from "./insights/RunInsightsTab";
import {
  UNKNOWN_COUNTS_REASON,
  debugFailuresBlockedReason,
} from "src/sections/test-detail/debugFailuresRule";
const LiveRunView = lazy(() => import("./live/LiveRunView"));
import LiveStopBanner from "./live/LiveStopBanner";
import {
  LIVE_STOP_BANNER_VARIANT,
  resolveStopBannerModel,
} from "./live/liveStop.constants";
import RunResultsHeader from "./live/RunResultsHeader";
import { RunShareButton } from "./live/RunShareDialog";
import { LIVE_RUN_VIEW_MODE } from "./live/runCost.constants";
import { LIVE_STAGE_TYPE } from "./live/stageRegistry.constants";
import { useLiveToResultsHandoff } from "./live/useLiveToResultsHandoff";

const EMPTY_LIVE_TRIALS = Object.freeze([]);

function LiveRunViewFallback() {
  return (
    <Stack
      data-testid="live-run-view-loading"
      spacing={2}
      sx={{ p: 2.5, width: "100%" }}
    >
      <Skeleton variant="rounded" height={56} />
      <Stack direction="row" spacing={2} sx={{ minHeight: 360 }}>
        <Skeleton variant="rounded" width={260} height={360} />
        <Skeleton variant="rounded" sx={{ flex: 1 }} height={360} />
      </Stack>
    </Stack>
  );
}

const EXPORT_MENU_TEXT_PROPS = {
  primaryTypographyProps: { typography: "s2", fontWeight: 500 },
  secondaryTypographyProps: {
    typography: "s3",
    color: "text.tertiary",
    sx: { whiteSpace: "normal" },
  },
};

function formatLiveWebRate(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  const pct = value > 1 ? value : value * 100;
  return `${Math.round(pct)}%`;
}

function BenchmarkRunOfficialScore({ envId, executionId, live, release }) {
  const benchmarkReport = useHarnessRunReport(envId, executionId, null, {
    live,
  });
  const officialBenchmarkScore =
    benchmarkReport.data?.officialBenchmarkScore || null;
  if (!officialBenchmarkScore) return null;
  return (
    <OfficialBenchmarkScoreCard
      officialScore={officialBenchmarkScore}
      release={release}
      sx={{ mt: 1.5, mb: 1.5 }}
    />
  );
}

BenchmarkRunOfficialScore.propTypes = {
  envId: PropTypes.string,
  executionId: PropTypes.string,
  live: PropTypes.bool,
  release: PropTypes.object,
};

/**
 * The designer-style run/execution detail page.
 *
 * Replaces the reused product `TestRunDetailView` at
 * `environments/:envId/runs/:testId/:executionId`. Phase 1 ports the designer's
 * `RunResults` chrome — the identity header and tab strip — over real run-level
 * data (`useRunDetail`).
 */
const RUN_TAB_PARAM = "runTab";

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
  // The open tab lives in `?runTab=` (the workspace keeps its own in `?tab=`),
  // so a reload or a shared link lands on it. Test runs is the bare URL; a tab
  // this run doesn't offer falls back to it.
  const [searchParams, setSearchParams] = useSearchParams();
  const linkedTab = searchParams.get(RUN_TAB_PARAM);
  // A Trials link waits on its tab while the runs load, instead of opening Test
  // runs and then jumping. A closed beta keeps the tab disabled, so not offered.
  const showTrials =
    hasTrials || (optimizationsLoading && linkedTab === "trials");
  const offered = {
    tasks: true,
    trials: showTrials && selfImprovementOpen,
    analytics: true,
    evaluate: backed,
    insights: backed,
    report: showReportTab,
    logs: true,
  };
  const tab = offered[linkedTab] ? linkedTab : "tasks";
  const setTab = (next) =>
    setSearchParams(
      (current) => {
        const params = new URLSearchParams(current);
        if (next === "tasks") params.delete(RUN_TAB_PARAM);
        else params.set(RUN_TAB_PARAM, next);
        return params;
      },
      { replace: true, state: location.state },
    );
  // Filters handed to the calls table from elsewhere on the page (an analytics
  // tile, a diagnosis issue). `seq` remounts the table so a repeat hand-off
  // re-applies even after the table's own filters were changed.
  const [tableHandoff, setTableHandoff] = useState({ filters: {}, seq: 0 });
  const openCallsWith = (filters) => {
    setTableHandoff((current) => ({ filters, seq: current.seq + 1 }));
    setTab("tasks");
  };
  // Calls ticked in the table and handed to the Evaluate tab. Each hand-off gets
  // a new seq, so it opens a fresh composer. Cleared once the person leaves that
  // composer; another run is another page (the page is keyed by the run).
  const [askFor, setAskFor] = useState(null);
  const askSeq = useRef(0);
  const askCalls = (callIds) => {
    askSeq.current += 1;
    setAskFor({ callIds, seq: askSeq.current });
    setTab("evaluate");
  };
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
  const { openCall, showCall, openById, openingId } = useOpenCallParam({
    executionId,
    tableQuery,
    tableShown: tab === "tasks",
    liveViewEnabled: liveViewAllowed,
  });
  const [debugging, setDebugging] = useState(false);
  const [costDrawerOpen, setCostDrawerOpen] = useState(false);
  const [launching, setLaunching] = useState(false);
  const [fixLaunching, setFixLaunching] = useState(false);
  const [briefOpen, setBriefOpen] = useState(false);
  // Set by Run Epoch: the imported failing cases the fix starts from.
  const [fixTargets, setFixTargets] = useState(null);
  const [exporting, setExporting] = useState(false);
  const [exportMenuAnchor, setExportMenuAnchor] = useState(null);
  const liveRun = useLiveRun(executionId, {
    enabled: liveViewAllowed && Boolean(executionId),
  });
  const liveRunMatchesCurrent =
    Boolean(liveRun?.run) &&
    (!liveRun.run.test_execution_id ||
      liveRun.run.test_execution_id === executionId);
  const matchedLiveRun = liveRunMatchesCurrent ? liveRun.run : null;
  const matchedLiveTrials = liveRunMatchesCurrent
    ? liveRun.trials
    : EMPTY_LIVE_TRIALS;
  const matchedLiveSnapshot = liveRunMatchesCurrent ? liveRun.snapshot : null;
  const isStaleLiveRun = Boolean(liveRun?.run) && !liveRunMatchesCurrent;
  const matchedLiveRunState = liveRunMatchesCurrent
    ? liveRun
    : {
        ...liveRun,
        snapshot: null,
        run: null,
        trials: EMPTY_LIVE_TRIALS,
        serverNow: null,
        isTerminal: false,
        isLoading: Boolean(liveRun?.isLoading || isStaleLiveRun),
      };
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
        currentRunCounts={
          liveRunMatchesCurrent ? matchedLiveRun.counts ?? null : null
        }
        currentRunStatus={
          liveRunMatchesCurrent ? matchedLiveRun.status ?? null : null
        }
      />
    ) : null;
  const isLiveRunTerminal = Boolean(
    liveRunMatchesCurrent &&
      (liveRun.isTerminal || isTerminalLiveRunStatus(matchedLiveRun?.status)),
  );
  const liveSnapshotActive = Boolean(
    liveViewAllowed && matchedLiveRun?.status && !isLiveRunTerminal,
  );
  const liveSnapshotPending = Boolean(
    liveViewAllowed &&
      Boolean(executionId) &&
      (liveRun.isLoading || isStaleLiveRun) &&
      !matchedLiveSnapshot &&
      !liveRun.error,
  );
  const {
    identity,
    stats,
    liveWebMetrics: runLiveWebMetrics,
    hasStepTrajectories,
    error: runError,
  } = useRunDetail(testId, executionId, {
    envName: env?.name,
    // A filter that narrows the table's counts would hide the rest of the
    // run's grading, so the header then reads the run itself.
    callsShown:
      (tab === "tasks" && countsWholeRun(tableQuery)) || liveSnapshotActive,
  });
  const liveWebMetrics = runLiveWebMetrics ?? null;
  const measuredPassRate = formatLiveWebRate(
    liveWebMetrics?.measured_pass_rate,
  );
  const botChallengeRate = formatLiveWebRate(
    liveWebMetrics?.bot_challenge_rate,
  );
  const showLiveWebMetrics =
    measuredPassRate != null || botChallengeRate != null;
  // RLDS and SFT read step trajectories; a run without any offers only CSV.
  const showTrajectoryExports = hasStepTrajectories === true;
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
  const openTask = callNav.openRow ?? openCall?.task ?? null;
  // The All Evaluations drawer and the table's eval column menus share one
  // edit form, one confirm and one re-run request, so a re-run sent from
  // either holds both.
  const evalRun = useRunEvalActions({ envId: env?.id, executionId });
  const rerunInRun = useRerunCallsInRun(executionId);
  const rerunEvalsInRun = useRerunEvalsInRun(executionId);
  const access = useSimulationAccess();

  const { allowed: fixAllowed } = useFeatureAllowed(CAPABILITY.FIX_MY_AGENT);
  // Keep the client bound: `useQueryClient().invalidateQueries` detached from
  // the client throws on `this.#queryCache` in react-query v5.
  const queryClient = useQueryClient();

  const executionStatus = identity?.executionStatus ?? null;
  // A finished run's grader verdicts can be reviewed and calibrated.
  const reviewable = REVIEWABLE_RUN_STATUSES.has(executionStatus);
  const scoringPending = identity?.scoringPending === true;
  const previous = useRef(null);
  useEffect(() => {
    const was = previous.current;
    previous.current = { executionId, executionStatus, scoringPending };
    if (!executionStatus || was?.executionId !== executionId) return;
    const finished =
      ACTIVE_EXECUTION_STATUSES.has(was.executionStatus) &&
      !ACTIVE_EXECUTION_STATUSES.has(executionStatus);
    const gradingChanged =
      was.executionStatus !== executionStatus &&
      (was.executionStatus === "evaluating" ||
        executionStatus === "evaluating" ||
        ["completed", "failed", "cancelled"].includes(executionStatus));
    if (finished || gradingChanged || (was.scoringPending && !scoringPending)) {
      // The header and every calls page: a filtered page that stopped polling
      // can now match calls whose verdicts just landed.
      queryClient.invalidateQueries({ queryKey: runResultsKey(executionId) });
      queryClient.invalidateQueries({ queryKey: runAnalyticsKey(executionId) });
      queryClient.invalidateQueries({
        queryKey: kpisQueryOptions(executionId).queryKey,
      });
      queryClient.invalidateQueries({ queryKey: compareRunsKeyPrefix });
      queryClient.invalidateQueries({ queryKey: callDetailKeyPrefix });
      queryClient.invalidateQueries({ queryKey: liveRunKey(executionId) });
      queryClient.invalidateQueries({
        queryKey: liveRunTrialsKeyPrefix(executionId),
      });
      queryClient.invalidateQueries({ queryKey: runCostKey(executionId) });
    }
  }, [executionStatus, scoringPending, executionId, queryClient]);

  const previousLiveViewRef = useRef({ executionId, wasLiveActive: false });
  useEffect(() => {
    const previousLive = previousLiveViewRef.current;
    previousLiveViewRef.current = {
      executionId,
      wasLiveActive: liveSnapshotActive,
    };
    if (
      previousLive.executionId === executionId &&
      previousLive.wasLiveActive &&
      isLiveRunTerminal
    ) {
      queryClient.invalidateQueries({ queryKey: runSummaryKey(executionId) });
      queryClient.invalidateQueries({ queryKey: runAnalyticsKey(executionId) });
      queryClient.invalidateQueries({
        queryKey: kpisQueryOptions(executionId).queryKey,
      });
      queryClient.invalidateQueries({ queryKey: compareRunsKeyPrefix });
      queryClient.invalidateQueries({ queryKey: callDetailKeyPrefix });
    }
  }, [executionId, liveSnapshotActive, isLiveRunTerminal, queryClient]);

  const openOptimization = (row) =>
    navigate(
      `${paths.dashboard.simulate.test}/${testId}/${executionId}/${row.id}`,
    );

  useEffect(() => {
    setCostDrawerOpen(false);
  }, [executionId]);

  const status = identity?.runState;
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
  const reliabilityEnabled = showLiveResultsHeader && !!identity && !live;
  const runReliabilityQuery = useRunReliability(executionId, {
    enabled: reliabilityEnabled,
  });
  const runReliability = runReliabilityQuery?.data ?? null;
  const waitingForReliabilityTrigger =
    showLiveResultsHeader &&
    !reliabilityEnabled &&
    (live || (!identity && !runError && !callsError));
  const runReliabilityPending = Boolean(
    showLiveResultsHeader &&
      !runReliability &&
      (runReliabilityQuery?.isLoading ||
        ((reliabilityEnabled || waitingForReliabilityTrigger) &&
          runReliabilityQuery?.isPending)),
  );
  const showLiveView =
    liveSnapshotActive ||
    (liveSnapshotPending && (!identity || live || isStaleLiveRun));
  const stopBannerVariant = live
    ? LIVE_STOP_BANNER_VARIANT.LIVE
    : LIVE_STOP_BANNER_VARIANT.RESULTS;
  const effectiveStop = matchedLiveRun?.stop ?? identity?.stop ?? null;
  const effectiveRunStatus = matchedLiveRun?.status ?? null;
  const effectiveVoice = Boolean(
    identity?.voice ||
      matchedLiveRun?.agent?.type_stage === LIVE_STAGE_TYPE.CALL,
  );
  const hasStopNotice = Boolean(
    effectiveStop &&
      resolveStopBannerModel(effectiveStop, {
        runStatus: effectiveRunStatus,
        voice: effectiveVoice,
        variant: stopBannerVariant,
      }),
  );
  // Why the person can't ask about this run: the Evaluate tab and the table's
  // "Ask a question" give the same reason.
  const askDisabledReason = !access.canRun
    ? "You don't have permission to ask about this run."
    : live
      ? "Wait for this run to finish before asking about its trials."
      : null;
  const hasBenchmarkReport = Boolean(env?.benchmarkRelease);
  const isBenchmark = Boolean(env?.benchmarkRelease?.isLocked);
  const stopNotice = stopNoticeOf(identity, live);
  // A new diagnosis needs enough connected calls and a failing one; the server
  // refuses the rest. Judged once the run has loaded; until then the server's refusal
  // is the guard, and the drawer shows it. An unknown connected count fails closed
  // here, even if a cached KPI read says a call failed; the shared rule stays open.
  const ruleBlocked = identity
    ? stats.connected == null
      ? UNKNOWN_COUNTS_REASON
      : debugFailuresBlockedReason({
          connectedCalls: stats.connected,
          failingCalls: stats.failingCalls,
        }) ??
        (stats.failingCalls == null
          ? "Waiting for the run’s Debug counts."
          : null)
    : null;
  // The header launches from failing cases without opening the diagnosis drawer.
  const { options: fixOptions } = useFixLaunchOptions(executionId, {
    enabled: fixAllowed && !!identity && !live && !fixRun,
  });
  const headerLaunchOpen = fixLaunching && !!fixTargets;
  // Read-only GET on finished non-fix runs so the Debug failures button shows
  // its credit estimate (or "Already analysed · free to view") and so a run
  // the rule blocks still stays openable when it already holds a diagnosis.
  const readDiagnosis =
    headerLaunchOpen || (access.canRun && !!identity && !live && !fixRun);
  // Only poll the full report while the drawer or header Run Epoch dialog is
  // open; otherwise a one-shot read is enough for button state and credit estimate.
  const diagnosis = useDebugAnalysis(readDiagnosis ? executionId : null, {
    poll: debugging || headerLaunchOpen,
  });
  // Allow opening the drawer to retry when the initial read of an existing
  // diagnosis failed; only block when we confirmed no diagnosis exists yet.
  const debugChecking = Boolean(
    access.canRun && !live && (runPending || (ruleBlocked && diagnosis.isLoading)),
  );
  const debugBlocked =
    ruleBlocked &&
    !diagnosis.isLoading &&
    !diagnosis.loadError &&
    diagnosis.analysis.status === "not_requested"
      ? ruleBlocked
      : null;
  const debugBlockedReasonId = useId();
  const showDebugBlockedReason = Boolean(
    !fixRun && access.canRun && !live && debugBlocked,
  );
  const debugTooltip = debugFailuresTooltip({
    canRun: access.canRun,
    live,
    debugBlocked,
    analysis: diagnosis.analysis,
  });
  const epoch = epochTargets(fixOptions);
  const importedCount = epoch.imported.length;
  // Both fixes start from a finished run's failing cases; a run with none has
  // nothing to fix, and the server refuses it.
  const fixable =
    !!identity &&
    !live &&
    !fixRun &&
    !!fixOptions?.scenarios?.some((one) => one.failing_sub_goals?.length);
  // Non-code / hosted platform agents (Vapi, Retell, endpoint) cannot run Epoch;
  // Debug failures remains available for diagnosis only.
  const diagnosisOnly =
    fixOptions?.blocked?.code === "fix_agent_not_editable" ||
    env?.agentMode === "connect_only" ||
    Boolean(env?.source?.kind && !isCodeSource(env.source));
  const canOfferEpoch = Boolean(
    fixAllowed && fixable && !diagnosisOnly && !env?.benchmarkRelease?.testOnly,
  );
  // A person's own coding agent fixes a finished run from its brief, gated as the
  // Epoch page's "Copy for coding agent" is. Only the header offers it: Debug
  // failures charges for a diagnosis, and the brief needs none.
  const codingAgentOn = useCodingAgentAttemptsEnabled();
  const canOfferCodingAgent = codingAgentOn && fixable && !diagnosisOnly;
  // finishedAt is a known gap (the executions row carries no end time), so the
  // sub-line reports when the run STARTED rather than inventing a finish.
  const startedLabel = identity?.startedAt ? fToNow(identity.startedAt) : "";
  // The agent version this run was pinned to (including branch @ sha for GitHub
  // agents), else the one it was recorded with, else the environment's test subject name.
  const subjectName =
    typeof env?.testSubject === "string"
      ? env.testSubject
      : env?.testSubject?.name || null;
  const versionLabel = formatAgentVersionLabel(
    identity?.pinnedAgentVersion,
    identity?.agentVersion,
  );
  const agentLabel = versionLabel || subjectName || "-";
  const connectedAgentName =
    isBenchmark && !isUnconnectedBenchmarkEnv(env)
      ? (typeof subjectName === "string" && subjectName.trim()) ||
        env?.composition?.agent?.name?.trim() ||
        null
      : null;
  const agentSubLine = connectedAgentName
    ? versionLabel && versionLabel !== "-"
      ? `${connectedAgentName} · ${versionLabel}`
      : connectedAgentName
    : `agent ${agentLabel}`;
  const envLabel = identity?.environmentVersion?.label
    ? `env ${identity.environmentVersion.label}`
    : null;
  const suiteLabel = identity?.suiteVersion?.label
    ? `${isBenchmark ? "tasks" : "scenarios"} ${identity.suiteVersion.label}`
    : null;
  // The sub-line keeps agent, env, scenarios and when; the rest of what the
  // run was pinned to is in its hover card.
  const runDetails = [
    env.name,
    `${stats.total} tasks`,
    suiteLabel,
    lockedVersionSplitInline(identity?.lockedVersion, identity?.split),
    identity?.seed != null && `seed ${identity.seed}`,
    startedLabel && `started ${startedLabel}`,
  ]
    .filter(Boolean)
    .join(" · ");
  // An interrupted run says how far it got and can resume the calls it left.
  const runCost = identity?.cost ?? null;
  const showRunCost = Boolean(
    runCost && runCost.reason !== "billing_off" && !fixRun,
  );
  const runLimitText =
    (parseCredits(runCost?.max_credits) ?? 0) > 0
      ? ` · limit ${formatCreditLimit(runCost.max_credits)}`
      : "";
  const harnessJobId = location.state?.harnessJobId ?? null;
  const resumeState = identity?.resume;
  const resume = useResumeRun(executionId);
  const lastResume = resumeState?.history?.at(-1);
  const rerunOptions = {
    initialPicks: {
      agent: identity?.pinnedAgentVersion?.id,
      environment: identity?.environmentVersion?.id,
      suite: identity?.suiteVersion?.id,
      split: identity?.split ?? undefined,
    },
    seed: identity?.seed ?? undefined,
    maxCredits: parseCredits(runCost?.max_credits) ?? undefined,
  };

  // A check run opened from a fix carries the fix page as its way back; it is
  // not in the Runs list, so Back would otherwise land somewhere without it.
  const back = () =>
    navigate(
      location.state?.backTo ??
        paths.dashboard.simulate.environments.workspaceTab(env.id, "runs"),
    );

  const exportResults = async (format = "csv") => {
    setExportMenuAnchor(null);
    setExporting(true);
    try {
      // What the table shows: its search and filters.
      await exportRunResults(executionId, tableQuery, { format });
      enqueueSnackbar("Run export downloaded", { variant: "success" });
    } catch (error) {
      enqueueSnackbar(await exportErrorMessage(error), {
        variant: "error",
      });
    } finally {
      setExporting(false);
    }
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
    <>
    {/* A backed run opens its evals, to grade again or add to; a
      client-only env keeps its store picker. */}
    <ViewerLock
      locked={!backed && !access.canEdit}
      title={WORKSPACE_COPY.viewer.evals}
    >
      <Button
        variant="outlined"
        size="small"
        onClick={() =>
          backed
            ? (setAllEvalsKey((k) => k + 1), setAllEvalsOpen(true))
            : setAddingEvals(true)
        }
        // A re-grade reads as running, but its evals stay reachable so the
        // drawer can say why they are locked until grading finishes.
        disabled={
          (!backed && !access.canEdit) ||
          (live && executionStatus !== "evaluating")
        }
        startIcon={
          <Iconify
            icon={
              backed
                ? "solar:play-circle-linear"
                : "solar:add-circle-linear"
            }
            width={14}
          />
        }
      >
        {backed ? "Run evals" : "Add evals"}
      </Button>
    </ViewerLock>
    <ViewerLock
      locked={!access.canEdit}
      title={WORKSPACE_COPY.viewer.export}
    >
      <Button
        variant="outlined"
        size="small"
        aria-haspopup="menu"
        aria-expanded={exportMenuAnchor ? "true" : undefined}
        onClick={(event) => setExportMenuAnchor(event.currentTarget)}
        disabled={!access.canEdit || live || exporting}
        startIcon={
          <Iconify icon="solar:download-minimalistic-linear" width={14} />
        }
        endIcon={
          <Iconify icon="solar:alt-arrow-down-linear" width={13} />
        }
      >
        {exporting ? "Exporting…" : "Export"}
      </Button>
    </ViewerLock>
    <Menu
      open={Boolean(exportMenuAnchor)}
      anchorEl={exportMenuAnchor}
      onClose={() => setExportMenuAnchor(null)}
      anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
      transformOrigin={{ vertical: "top", horizontal: "right" }}
      slotProps={{ paper: { sx: { mt: 0.5, width: 300 } } }}
    >
      <MenuItem onClick={() => exportResults("csv")}>
        <ListItemIcon>
          <Iconify icon="solar:document-text-linear" width={14} />
        </ListItemIcon>
        <ListItemText
          {...EXPORT_MENU_TEXT_PROPS}
          primary="Export CSV"
          secondary="Filtered calls and evaluation scores as CSV"
        />
      </MenuItem>
      {showTrajectoryExports && (
        <MenuItem onClick={() => exportResults("rlds_jsonl")}>
          <ListItemIcon>
            <Iconify icon="solar:database-linear" width={14} />
          </ListItemIcon>
          <ListItemText
            {...EXPORT_MENU_TEXT_PROPS}
            primary="Export RLDS (JSONL)"
            secondary="Step-level visual trajectories as RLDS JSONL"
          />
        </MenuItem>
      )}
      {showTrajectoryExports && (
        <MenuItem onClick={() => exportResults("sft_jsonl")}>
          <ListItemIcon>
            <Iconify icon="solar:chat-square-code-linear" width={14} />
          </ListItemIcon>
          <ListItemText
            {...EXPORT_MENU_TEXT_PROPS}
            primary="Export SFT (JSONL)"
            secondary="Measured episodes formatted for supervised fine-tuning"
          />
        </MenuItem>
      )}
    </Menu>
    {!liveViewAllowed &&
      resumeState?.resumable &&
      (fixRun ||
        (runCost?.stopped_by !== "run_limit" &&
          runCost?.stopped_by !== "org_limit")) && (
        <ViewerLock
          locked={!access.canRun}
          title={WORKSPACE_COPY.viewer.run}
        >
          <Button
            variant="outlined"
            size="small"
            disabled={!access.canRun || live || resume.isPending}
            startIcon={<Iconify icon="solar:play-linear" width={14} />}
            onClick={() => resume.mutate()}
          >
            {resume.isPending ? "Resuming…" : "Resume"}
          </Button>
        </ViewerLock>
      )}
    {fixRun?.source_execution_id && executionStatus === "completed" && (
      <Button
        variant="outlined"
        size="small"
        onClick={() =>
          navigate(
            paths.dashboard.simulate.environments.compare(env.id, [
              fixRun.source_execution_id,
              executionId,
            ]),
          )
        }
        startIcon={<Iconify icon="solar:chart-2-linear" width={14} />}
      >
        Compare with original run
      </Button>
    )}
    {!fixRun &&
      (onStartRun ||
        (!!identity &&
          !live &&
          liveViewAllowed &&
          resumeState?.resumable &&
          resumeState.unfinished > 0)) && (
        <ViewerLock locked={!access.canRun} title={WORKSPACE_COPY.viewer.run}>
          <RunAgainMenu
            executionId={executionId}
            canRun={access.canRun}
            finished={!!identity && !live}
            runStarting={runStarting}
            trials={identity?.trials || 1}
            scenarioIds={identity?.scenarioIds}
            statsFailed={stats?.failed}
            resume={resumeState}
            interruptedCount={
              liveRunMatchesCurrent
                ? liveRun.run.counts?.interrupted ?? null
                : null
            }
            notStartedCount={
              liveRunMatchesCurrent
                ? liveRun.run.counts?.not_started ?? null
                : null
            }
            onReevaluate={
              backed
                ? () => {
                    setAllEvalsKey((current) => current + 1);
                    setAllEvalsOpen(true);
                  }
                : undefined
            }
            onRerun={
              onStartRun
                ? (only, rerunTrials, keys) =>
                    onStartRun(keys, rerunTrials, {
                      ...rerunOptions,
                      rerun: { sourceRunId: executionId, only },
                    })
                : undefined
            }
            onStartRun={
              onStartRun
                ? (keys, rerunTrials) =>
                    onStartRun(keys, rerunTrials, rerunOptions)
                : undefined
            }
            onStartRunWithCurrentVersions={
              onStartRun
                ? (keys, rerunTrials) => onStartRun(keys, rerunTrials)
                : undefined
            }
          />
        </ViewerLock>
      )}
    {canOfferEpoch && (
      <ViewerLock
        locked={!access.canRun}
        title={WORKSPACE_COPY.viewer.run}
      >
        <Tooltip
          describeChild
          title={
            !access.canRun
              ? ""
              : importedCount
                ? `Starts an epoch from the ${importedCount} failing scenario${importedCount === 1 ? "" : "s"} that came from imported evidence.`
                : "Start from this run’s failing scenarios without requesting a diagnosis."
          }
        >
          <Button
            variant="outlined"
            size="small"
            disabled={!access.canRun}
            onClick={() => {
              setFixTargets({
                keys: importedCount ? epoch.keys : undefined,
                note: importedCount ? epochTargetsNote(epoch) : undefined,
              });
              setFixLaunching(true);
            }}
            startIcon={
              <Iconify icon="solar:magic-stick-3-linear" width={14} />
            }
          >
            Run Epoch
          </Button>
        </Tooltip>
      </ViewerLock>
    )}
    {canOfferCodingAgent && (
      <Tooltip describeChild title={FIX_WITH_CODING_AGENT_HINT}>
        <FixWithCodingAgentButton onClick={() => setBriefOpen(true)} />
      </Tooltip>
    )}
    {!fixRun && (
      <ViewerLock
        locked={!access.canRun}
        title={WORKSPACE_COPY.viewer.run}
      >
        <Tooltip
          arrow
          describeChild
          placement="bottom-end"
          title={debugTooltip}
        >
          {/* A disabled button takes no focus; its wrapper does, so the reason
            reaches the keyboard and screen readers. */}
          <Box
            component="span"
            tabIndex={debugBlocked ? 0 : undefined}
            aria-describedby={
              showDebugBlockedReason ? debugBlockedReasonId : undefined
            }
            sx={{ display: "inline-flex" }}
          >
            <Button
              variant="contained"
              color="primary"
              size="small"
              onClick={() => setDebugging(true)}
              // Until the run's counts arrive, the rule can't be judged.
              disabled={
                !access.canRun ||
                live ||
                !!debugBlocked ||
                !identity ||
                debugChecking
              }
              aria-busy={debugChecking || undefined}
              startIcon={
                debugChecking ? (
                  <CircularProgress size={14} color="inherit" />
                ) : (
                  <Iconify icon="solar:magnifer-linear" width={14} />
                )
              }
            >
              Debug failures
            </Button>
          </Box>
        </Tooltip>
      </ViewerLock>
    )}
    </>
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
        <>
          <RunResultsHeader
            key={executionId}
            executionId={executionId}
            run={matchedLiveRun}
            trials={matchedLiveTrials}
            envName={env?.name}
            onBack={back}
            reliability={runReliability}
            reliabilityPending={runReliabilityPending}
            reliabilitySlot={
              <ReliabilityHeadline
                executionId={executionId}
                enabled={!!identity && !live}
                compact
              />
            }
            shareSlot={
              <RunShareButton
                executionId={executionId}
                runStatus={matchedLiveRun?.status}
                runLabel={
                  [
                    Number.isFinite(matchedLiveRun?.ordinal)
                      ? `Run ${matchedLiveRun.ordinal}`
                      : null,
                    env?.name || null,
                  ]
                    .filter(Boolean)
                    .join(" · ") || null
                }
                iconOnly
              />
            }
            actions={headerActions}
          />
          {identity?.buildNotice && (
            <Alert
              severity="warning"
              sx={{ mx: 2, mt: 1.5 }}
              data-testid="run-build-notice"
            >
              {identity.buildNotice}
            </Alert>
          )}
        </>
      ) : (
        /* A narrow header wraps its buttons under the title, never over it. */
        <Stack
          direction="row"
          alignItems="center"
          flexWrap="wrap"
          useFlexGap
          columnGap={2}
          rowGap={1}
          data-testid="run-detail-header"
          sx={{
            px: 3,
            py: 1.25,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          {/* Keep the Back button paired with a shrinkable title/status group so narrow headers wrap actions underneath without stranding Back or overflowing. */}
          <Stack
            direction="row"
            alignItems="center"
            spacing={1.5}
            data-testid="run-detail-header-identity"
            sx={{ flex: "1 1 320px", minWidth: 0 }}
          >
            <IconButton
              size="small"
              onClick={back}
              aria-label="Back"
              sx={{ flexShrink: 0 }}
            >
              <Iconify
                icon="solar:alt-arrow-left-linear"
                width={16}
                sx={{ color: "text.subtitle" }}
              />
            </IconButton>

            <Box sx={{ flex: 1, minWidth: 0 }}>
              <Stack
                direction="row"
                alignItems="center"
                flexWrap="wrap"
                useFlexGap
                columnGap={1}
                rowGap={0.5}
                sx={{ minWidth: 0 }}
              >
              {identity && !fixRun && identity.ordinal != null && (
                <Box
                  sx={{
                    width: 24,
                    height: 24,
                    borderRadius: "4px",
                    flexShrink: 0,
                    display: "grid",
                    placeItems: "center",
                    typography: "s3",
                    fontWeight: 600,
                    color: identity.color,
                    bgcolor: (theme) =>
                      alpha(runColorValue(theme, identity.ordinal), 0.12),
                  }}
                >
                  {identity.letter}
                </Box>
              )}
              {runPending ? (
                <Skeleton
                  variant="rounded"
                  width={72}
                  height={18}
                  data-testid="run-title-skeleton"
                />
              ) : (
                <Typography noWrap sx={{ typography: "m1", fontWeight: 600 }}>
                  {fixRun ? (
                    <>
                      {`Check run ${fixRun.label} for `}
                      <Link
                        component={RouterLink}
                        href={paths.dashboard.simulate.environments.improvement(
                          env.id,
                          fixRun.id,
                        )}
                        color="inherit"
                        underline="always"
                      >
                        this Epoch
                      </Link>
                    </>
                  ) : identity ? (
                    identity.ordinal != null ? (
                      `Run ${identity.ordinal}`
                    ) : identity.runNumber != null ? (
                      `Run #${identity.runNumber}`
                    ) : (
                      identity.name || "Simulation Run"
                    )
                  ) : (
                    "Run"
                  )}
                </Typography>
              )}
              {identity?.agentDiffers && (
                <AgentDiffersTag
                  agentVersion={identity.pinnedAgentVersion}
                  environmentVersion={identity.environmentVersion}
                />
              )}
              {status && (
                <StatusChip
                  status={status}
                  label={waitingCapacityLabel(status, identity?.capacityQueue)}
                  tip={stopTipOf(identity?.stop)}
                />
              )}
              <ReliabilityHeadline
                executionId={executionId}
                enabled={!!identity && !live}
              />
              {showLiveWebMetrics && (
                <Stack
                  direction="row"
                  alignItems="center"
                  spacing={0.75}
                  data-testid="live-web-metrics-strip"
                >
                  {measuredPassRate != null && (
                    <Tooltip
                      arrow
                      title="Pass rate across measured live-web episodes, excluding bot challenges and provider errors."
                    >
                      <Chip
                        size="small"
                        variant="outlined"
                        color="default"
                        data-testid="live-web-measured-pass-rate"
                        label={`Measured pass rate: ${measuredPassRate}`}
                      />
                    </Tooltip>
                  )}
                  {botChallengeRate != null && (
                    <Tooltip
                      arrow
                      title="Share of live-web episodes blocked by an external bot challenge and marked unmeasured."
                    >
                      <Chip
                        size="small"
                        variant="outlined"
                        color={
                          Number(liveWebMetrics?.bot_challenge_rate) > 0
                            ? "warning"
                            : "default"
                        }
                        data-testid="live-web-bot-challenge-rate"
                        label={`Bot challenge rate: ${botChallengeRate}`}
                      />
                    </Tooltip>
                  )}
                </Stack>
              )}
              {showRunCost && (
                <Tooltip
                  arrow
                  title="Credits used at standard rates, before included plan allowances. Click to view breakdown."
                >
                  <ButtonBase
                    data-testid="run-header-cost"
                    onClick={() => setCostDrawerOpen(true)}
                    sx={{
                      px: 0.75,
                      py: 0.25,
                      borderRadius: 1,
                      color: "text.secondary",
                      "&:hover": {
                        bgcolor: "action.hover",
                        color: "text.primary",
                      },
                    }}
                  >
                    <Typography
                      noWrap
                      sx={{
                        typography: "s2",
                        color: "inherit",
                        fontVariantNumeric: "tabular-nums",
                      }}
                    >
                      {runCost.credits == null
                        ? `Cost unavailable${runLimitText}`
                        : `${formatRunCreditsWithUnit(runCost.credits)} · ${runCost.state === "final" ? "final" : "provisional"}${runLimitText}`}
                    </Typography>
                  </ButtonBase>
                </Tooltip>
              )}
              {!fixRun && (
                <StopRunControl
                  executionId={executionId}
                  stoppable={!!identity?.stoppable}
                  runStatus={identity?.status}
                  liveViewEnabled={liveViewAllowed}
                  label="Stop simulation"
                />
              )}
            </Stack>
            {runPending ? (
              <Box sx={{ height: 16, display: "flex", alignItems: "center" }}>
                <Skeleton variant="rounded" width={200} height={10} />
              </Box>
            ) : (
              <Tooltip
                arrow
                describeChild
                placement="bottom-start"
                title={runDetails}
              >
                <Typography
                  noWrap
                  sx={{
                    typography: "s3",
                    color: "text.subtitle",
                    width: "fit-content",
                    maxWidth: "100%",
                    borderRadius: 0.5,
                    "&:focus-visible": {
                      outline: "2px solid",
                      outlineColor: "border.focus",
                      outlineOffset: 2,
                    },
                  }}
                  tabIndex={0}
                >
                  {/* No summary yet: name the environment, not 'agent -'. */}
                  {identity ? agentSubLine : env.name}
                  {envLabel ? ` · ${envLabel}` : ""}
                  {suiteLabel ? ` · ${suiteLabel}` : ""}
                  {/* Before the time, so a narrow header cuts the time, not this. */}
                  {resumeState?.resumable
                    ? ` · ${resumeState.unfinished} not finished`
                    : ""}
                  {startedLabel ? ` · ${startedLabel}` : ""}
                  {lastResume ? ` · resumed ${fToNow(lastResume.at)}` : ""}
                </Typography>
              </Tooltip>
            )}
              {identity?.buildNotice && (
                <Alert
                  severity="warning"
                  sx={{ mt: 1 }}
                  data-testid="run-build-notice"
                >
                  {identity.buildNotice}
                </Alert>
              )}
            </Box>
          </Stack>

          {/* The actions wrap as one group, under the title when they don't fit beside it. */}
          <Stack
            direction="row"
            alignItems="center"
            flexWrap="wrap"
            useFlexGap
            gap={2}
            data-testid="run-detail-header-actions"
            sx={{ flexShrink: 0 }}
          >
            {headerActions}
          </Stack>
        </Stack>
      )}
      {showDebugBlockedReason && (
        <Typography
          id={debugBlockedReasonId}
          variant="caption"
          color="text.secondary"
          sx={{ display: "block", textAlign: "right", mt: -1, mb: 1.5 }}
        >
          {debugBlocked}
        </Typography>
      )}
      {creditBanner}

      {!fixRun && (
        <StoppedAtLimitBanner
          executionId={executionId}
          cost={runCost}
          live={live}
          resumable={Boolean(resumeState?.resumable)}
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

      {status === "waiting_for_capacity" &&
        !stopNotice?.live &&
        (() => {
          const cq = identity?.capacityQueue;
          const posText = formatQueuePosition(cq?.position);
          if (cq?.wait_exceeded === true) {
            const durationText = formatWaitDuration(cq?.max_wait_seconds);
            const prefix = durationText
              ? `Waiting longer than expected (over ${durationText})`
              : "Waiting longer than expected";
            const message = posText
              ? `${prefix} — ${posText}. Your run is still in line and will start automatically when capacity frees up, or you can stop it to cancel.`
              : `${prefix}. Your run is still in line and will start automatically when capacity frees up, or you can stop it to cancel.`;
            return (
              <Alert
                severity="warning"
                data-testid="run-capacity-queue-notice"
                icon={<Iconify icon="solar:clock-circle-linear" width={16} />}
                sx={{ mx: 2, mt: 1.5, flexShrink: 0 }}
              >
                <Box
                  component="span"
                  data-testid="run-capacity-wait-exceeded-notice"
                >
                  {message}
                </Box>
              </Alert>
            );
          }
          const message =
            cq?.reason === "org_capacity"
              ? posText
                ? `Waiting for capacity — ${posText} for your organization. Your run will start automatically when a slot frees up.`
                : "Waiting for capacity for your organization. Your run will start automatically when a slot frees up."
              : posText
                ? `Waiting for capacity — ${posText}. Your run will start automatically when a sandbox frees up.`
                : "Waiting for capacity. Your run will start automatically when a sandbox frees up.";
          return (
            <Typography
              data-testid="run-capacity-queue-notice"
              sx={{
                mx: 2,
                mt: 1.5,
                px: 1.5,
                py: 1,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "8px",
                typography: "s2",
                color: "text.secondary",
                flexShrink: 0,
              }}
            >
              {message}
            </Typography>
          );
        })()}
      {!liveViewAllowed && stopNotice?.live && (
        <Typography
          data-testid="run-stop-notice"
          sx={{
            mx: 2,
            mt: 1.5,
            px: 1.5,
            py: 1,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
            typography: "s2",
            color: "text.secondary",
            flexShrink: 0,
          }}
        >
          {stopNotice.body}
        </Typography>
      )}
      {!liveViewAllowed && stopNotice && !stopNotice.live && (
        <Alert
          data-testid="run-stop-notice"
          severity={stopNotice.bad ? "warning" : "info"}
          icon={
            <Iconify
              icon={
                stopNotice.bad
                  ? "solar:danger-triangle-linear"
                  : "solar:stop-circle-linear"
              }
              width={14}
            />
          }
          sx={{
            mx: 2,
            mt: 1.5,
            flexShrink: 0,
          }}
        >
          <Typography sx={{ typography: "s2", fontWeight: 600 }}>
            {stopNotice.title}
          </Typography>
          <Typography sx={{ typography: "s2", mt: 0.25 }}>
            {stopNotice.body}
          </Typography>
        </Alert>
      )}

      {liveViewAllowed && hasStopNotice && (
        <Box
          data-testid="run-stop-notice"
          sx={{ mx: 2, mt: 1.5, flexShrink: 0 }}
        >
          <LiveStopBanner
            stop={effectiveStop}
            runStatus={effectiveRunStatus}
            voice={effectiveVoice}
            variant={stopBannerVariant}
          />
        </Box>
      )}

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
          <CustomTabs
            value={tab}
            onChange={(_, v) => setTab(v)}
            sx={{
              boxShadow: "none",
              borderBottom: "1px solid",
              borderColor: "divider",
              mb: 2,
            }}
          >
            <Tab
              value="tasks"
              label={
                showLiveResultsHeader
                  ? `Results (${liveHandoff.summary.evaluated})`
                  : identity
                    ? `Test runs (${stats.total})`
                    : "Test runs"
              }
            />
            {showTrials && (
              <Tab
                value="trials"
                disabled={!selfImprovementOpen}
                label={
                  <>
                    {hasTrials
                      ? `Trials (${optimizationRuns.length})`
                      : "Trials"}
                    {!selfImprovementOpen && <BetaChip />}
                  </>
                }
              />
            )}
            <Tab value="analytics" label="Analytics" />
            {backed && <Tab value="evaluate" label="Evaluate" />}
            {backed && <Tab value="insights" label="Insights" />}
            {showReportTab && <Tab value="report" label="Report" />}
            <Tab value="logs" label="Logs" />
          </CustomTabs>

          {tab === "tasks" && (
            <>
              {hasBenchmarkReport && (
                <Box sx={{ mb: 1.5 }}>
                  <Typography
                    sx={{
                      typography: "s2",
                      fontWeight: 600,
                      color: "text.secondary",
                    }}
                  >
                    {BENCHMARK_COPY.extraEvalsTitle}
                  </Typography>
                  <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                    {BENCHMARK_COPY.extraEvalsNote}
                  </Typography>
                </Box>
              )}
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
                // Ticked calls re-run inside this run (their rows are refilled
                // in place), are graded again inside it (evals only, no new
                // calls), or re-run as a new simulation, through the same
                // start as any run: that one opens the new run. It opens on All
                // scenarios with the ticked ones, as a split runs whole.
                onRerunScenarios={
                  onStartRun && !fixRun
                    ? (keys, trials) =>
                        onStartRun(keys, trials, {
                          ...rerunOptions,
                          initialPicks: {
                            ...rerunOptions.initialPicks,
                            split: undefined,
                          },
                        })
                    : null
                }
                onRerunInRun={fixRun ? null : rerunInRun.mutate}
                onRerunEvalsInRun={fixRun ? null : rerunEvalsInRun.mutate}
                onAskCalls={backed && !fixRun ? askCalls : null}
                askDisabledReason={askDisabledReason}
                onLoadErrorChange={setCallsError}
                runTrials={identity?.trials || 1}
                trialsInPlan={trialsInPlan}
                rerunDisabledReason={
                  !access.canRun
                    ? WORKSPACE_COPY.viewer.run
                    : live
                      ? "Wait for this run to finish before re-running calls"
                      : runStarting
                        ? "Starting the run…"
                        : rerunInRun.isPending
                          ? "Starting the re-run…"
                          : rerunEvalsInRun.isPending
                            ? "Starting the eval re-run…"
                            : null
                }
              />
            </>
          )}

          {tab === "trials" && showTrials && (
            <SectionCard
              title="Self-improvement runs"
              subtitle="Optimizations launched against this run"
              action={
                <Button
                  variant="outlined"
                  size="small"
                  onClick={() => setLaunching(true)}
                  startIcon={
                    <Iconify icon="solar:magic-stick-3-linear" width={14} />
                  }
                >
                  Launch optimization
                </Button>
              }
              sx={{ border: "none" }}
            >
              <OptimizationRunsList
                runs={optimizationRuns}
                isLoading={optimizationsLoading}
                onOpen={openOptimization}
              />
            </SectionCard>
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
              runLabel={
                fixRun
                  ? `Check run ${fixRun.label}`
                  : identity
                    ? `Run ${identity.ordinal}`
                    : "This run"
              }
              disabledReason={askDisabledReason}
              canStop={!!access.canRun}
              onOpenCall={(callId) => openById(callId)}
              askFor={askFor}
              onAskCallsUsed={() => setAskFor(null)}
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
                runLabel={
                  fixRun
                    ? `Check run ${fixRun.label}`
                    : identity
                      ? `Run ${identity.ordinal}`
                      : "This run"
                }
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
                  canOfferEpoch && access.canRun
                    ? ({ scenarioKeys, brief }) => {
                        // Only a case that failed can be a target: a passing one is also a
                        // must-pass case, and the server refuses a fix whose targets passed.
                        const fixable = new Set(
                          (fixOptions?.scenarios ?? [])
                            .filter((one) => one.failing_sub_goals?.length)
                            .map((one) => one.key),
                        );
                        const keys = scenarioKeys.filter((key) =>
                          fixable.has(key),
                        );
                        // With none of the finding's cases fixable the form opens on its own
                        // suggestion, so the finding's brief does not go beside cases it
                        // does not describe.
                        setFixTargets({
                          keys: keys.length ? keys : undefined,
                          note: keys.length ? brief || undefined : undefined,
                        });
                        setFixLaunching(true);
                      }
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

      {backed && (
        <AllEvaluationsDrawer
          open={allEvalsOpen}
          listKey={allEvalsKey}
          onClose={() => setAllEvalsOpen(false)}
          env={env}
          runTestId={testId}
          executionId={executionId}
          canRun={executionStatus === "completed"}
          grading={executionStatus === "evaluating"}
          rerunPending={evalRun.isPending}
          editOpen={evalRun.editOpen}
          onRerun={evalRun.requestRerun}
          onEdit={evalRun.requestEdit}
          onAddEvaluations={() => setAddingEvals(true)}
        />
      )}
      {backed && <RunEvalDialogs env={env} {...evalRun.dialogProps} />}

      {/* The same picker the Evaluations tab opens. Adding from here binds
          the eval to the environment exactly as the tab's add does and then
          grades this run's finished calls by name; the drawer shows the
          counts the run endpoint returns. Only a backed environment has a
          backend to call — a client/template env (reachable here via the
          `?mockRuns=1` QA switch) gets the same store-only picker the
          Evaluations tab falls back to. */}
      {backed ? (
        <AddEvaluationDrawer
          open={addingEvals}
          env={env}
          executionId={executionId}
          onClose={() => setAddingEvals(false)}
        />
      ) : (
        <AddEvalsDrawer
          open={addingEvals}
          onClose={() => setAddingEvals(false)}
          env={env}
          envState={envState}
          existingIds={
            new Set(
              (envState?.evals || []).map((e) =>
                typeof e === "string" ? e : e?.id,
              ),
            )
          }
          onAdd={() => setAddingEvals(false)}
        />
      )}

      {showRunCost && (
        <RunCostDrawer
          open={costDrawerOpen}
          onClose={() => setCostDrawerOpen(false)}
          executionId={executionId}
          runLabel={identity ? `Run ${identity.ordinal}` : "This run"}
          summary={runCost}
          harnessJobId={harnessJobId}
          live={live}
        />
      )}

      <CallDrawer
        task={openTask}
        reviewable={reviewable}
        trials={trialsOf(callNav.rows, openTask)}
        onPickTrial={(id) => {
          const row = callNav.rows.find((one) => one.id === id);
          // A trial that isn't a loaded row (a scenario row lists them all)
          // opens by id.
          if (!row) {
            openById(id);
            return;
          }
          showCall({
            task: row,
            source: openCall?.source ?? "table",
            page: openCall?.page ?? null,
          });
        }}
        onOpenTrial={openById}
        openingId={openingId}
        executionId={backed ? executionId : null}
        agentType={stats.agentType}
        runLive={live}
        runCompletedAt={identity?.completedAt}
        onClose={() => showCall(null)}
        hasPrev={callNav.hasPrev}
        hasNext={callNav.hasNext}
        onPrev={callNav.onPrev}
        onNext={callNav.onNext}
      />

      <FixMyAgentDrawer
        open={debugging}
        onClose={() => setDebugging(false)}
        envId={backed ? env?.id : null}
        executionId={executionId}
        canRegrade={executionStatus === "completed"}
        stats={stats}
        blockedReason={ruleBlocked}
        diagnosisOnly={diagnosisOnly}
        evalsUpdatedAt={identity?.evalsUpdatedAt ?? null}
        onLaunch={() => {
          setDebugging(false);
          setFixTargets(null);
          setFixLaunching(true);
        }}
        onViewCalls={(callExecutionIds) => {
          setDebugging(false);
          openCallsWith({ callExecutionId: callExecutionIds });
        }}
      />

      {canOfferCodingAgent && (
        <CodingAgentBriefDrawer
          open={briefOpen}
          onClose={() => setBriefOpen(false)}
          sourceRunId={executionId}
        />
      )}

      {fixAllowed && (
        <LaunchFixDialog
          open={fixLaunching}
          onClose={() => setFixLaunching(false)}
          envId={env.id}
          sourceRunId={executionId}
          initialTargets={fixTargets?.keys}
          initialNote={fixTargets?.note}
          diagnosisUnavailable={
            headerLaunchOpen &&
            !diagnosis.isLoading &&
            !diagnosis.loadError &&
            diagnosis.analysis.status !== "completed"
          }
        />
      )}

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

async function exportErrorMessage(error) {
  const fallback = "Run export could not be generated";
  const data = error?.response?.data;
  try {
    if (typeof Blob !== "undefined" && data instanceof Blob) {
      const raw =
        typeof data.text === "function"
          ? await data.text()
          : await new Promise((resolve, reject) => {
              const reader = new FileReader();
              reader.onload = () => resolve(String(reader.result ?? ""));
              reader.onerror = () => reject(reader.error);
              reader.readAsText(data);
            });
      const parsed = JSON.parse(raw);
      const msg = parsed?.detail || parsed?.message || parsed?.error;
      if (typeof msg === "string" && msg.trim()) return msg.trim();
    } else if (data && typeof data === "object") {
      const msg = data.detail || data.message || data.error;
      if (typeof msg === "string" && msg.trim()) return msg.trim();
    }
  } catch {
    return fallback;
  }
  if (error && typeof error === "object") {
    const explicit = error.detail || error.error;
    if (typeof explicit === "string" && explicit.trim()) {
      return explicit.trim();
    }
    if (
      !(error instanceof Error) &&
      typeof error.message === "string" &&
      error.message.trim()
    ) {
      return error.message.trim();
    }
  }
  return fallback;
}

function stopNoticeOf(identity, live) {
  const stop = identity?.stop;
  if (!stop) return null;
  const voice = Boolean(identity?.voice);
  if (live) return { live: true, body: stopLiveLineOf(stop, { voice }) };
  const note = stopNoteOf(stop, { voice });
  return note
    ? {
        ...note,
        bad: ["unconfirmed", "cleanup_failed"].includes(stop.status),
      }
    : null;
}
