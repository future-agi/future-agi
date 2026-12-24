import {
  Suspense,
  useCallback,
  useEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { enqueueSnackbar } from "notistack";
import { Alert, Box, Button, Stack } from "@mui/material";
import {
  useLocation,
  useNavigate,
  useParams,
  useMatch,
  useSearchParams,
  Outlet,
} from "react-router-dom";

import {
  CONTINUABLE_DESIGN_CODES,
  designProgress,
  errorMessage,
} from "src/pages/dashboard/harness/harnessShared";
import { paths } from "src/routes/paths";
import {
  adaptationRun,
  automaticRunOutcome,
  refreshAfterRunStart,
  runSimulationTarget,
} from "src/api/simulate-environments/runs";
import { myEnvironmentsListKey } from "src/api/simulate-environments/environments";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEnvironmentBuildLogs } from "src/api/simulate-environments/sandboxLogs";
import {
  LogsDrawer,
  firstErrorOf,
} from "src/sections/simulate/components/logs";
import {
  useEnvironment,
  canRunHeader,
  isVersioningPending,
  stageOutputsToWorld,
  harnessEnvironmentKey,
  harnessEnvironmentQuery,
  useHarnessJob,
  designOf,
} from "src/api/simulate-environments/environment";
import { useBuildProgress } from "src/api/simulate-environments/buildProgress";
import { toScenarioRow } from "src/api/simulate-environments/harnessDetail";
import { useWorkspaceChat } from "src/api/simulate-environments/workspaceChat";
import {
  harnessIdempotencyKey,
  sendHarnessConversationMessage,
} from "src/api/harness/harness";
import {
  continueHarnessDesign,
  uploadHarnessDesignDocument,
} from "src/api/harness/releases";
import {
  getRunByIdempotencyKey,
  runHarnessEnvironment,
} from "src/api/simulate-environments/harnessEnvironments";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import {
  environmentVersionsKey,
  useEnvironmentVersions,
  useNudges,
} from "src/api/simulate-environments/versions";
import { refreshReadiness } from "src/api/simulate-environments/readiness";
import { useEnvironmentSourceReview } from "src/api/simulate-environments/sourceImports";
import { designReviewKey } from "src/api/simulate-environments/designReview";
import { CreditExhaustionBanner } from "src/components/CreditExhaustionBanner";
import { LoadingScreen } from "src/components/loading-screen";
import { useCreditExhaustion } from "src/hooks/use-credit-exhaustion";

import {
  resolveScenarioSelection,
  runnableScenarioKey,
} from "src/api/simulate-environments/scenarioSelection";
import { useEnvironmentsStore } from "../store/useEnvironmentsStore";
import { useEnvState } from "../store/envState";
import {
  BENCHMARK_COPY,
  isBenchmarkAwaitingAgent,
} from "../benchmarks/benchmarkCopy";
import {
  BUILD_STATUS,
  DESIGN_STATE,
  ENV_STATUS,
  APPLYING_SOURCES_STAGE,
  SOURCE_REVIEW_STAGES,
  STATUS_META,
} from "../myEnvironments.constants";
import { waitingCapacityTooltip } from "./runs/runs.constants";
import ChatSplitPane from "../components/ChatSplitPane";
import EmptyState from "../components/EmptyState";
import BuilderConsole from "../buildEnvironment/console/BuilderConsole";
import { CONSOLE_COPY } from "../buildEnvironment/build.constants";
import { subscribeScenarioSelection } from "../buildEnvironment/console/scenarioSelectionBus";
import { injectComposerScaffold } from "../buildEnvironment/console/composerScaffoldBus";
import BuildingStage from "../buildEnvironment/building/BuildingStage";
import DesignProgress from "src/pages/dashboard/harness/DesignProgress";
import ReviewTheDesign from "./adaptation/ReviewTheDesign";
import CustomizeTheCopy from "./customize/CustomizeTheCopy";
import WorkspaceHeader from "./WorkspaceHeader";
import DesignReviewStage from "./designReview/DesignReviewStage";
import ReviewSources from "./designReview/ReviewSources";
import BuildStrip from "./designReview/BuildStrip";
import useDesignReviewController from "./designReview/useDesignReviewController";
import { REVIEW_COPY } from "./designReview/designReview.constants";
import {
  resolveSourceReviewState,
  withReviewHeaderStatus,
} from "./designReview/designReview.utils";
import AgentMoveBanner from "./AgentMoveBanner";
import ContinueFixingBanner from "./ContinueFixingBanner";
import VersionBar from "./VersionBar";
import WorkspaceDraftBar from "./drafts/WorkspaceDraftBar";
import TemplateLockBanner from "./TemplateLockBanner";
import WorkspacePanels from "./WorkspacePanels";
import RlTrainingDrawer from "./rl/RlTrainingDrawer";
import rlNotReadyReason from "./rl/rlNotReadyReason";
import RunDialog from "./run/RunDialog";
import useFixInChat from "./run/readiness/useFixInChat";
import {
  inlineRunError,
  isRunNotCreatedError,
  isRunSubmitUnconfirmed,
} from "./run/runErrors";
import {
  LIVE_RUN_PLAN_COPY,
  RUN_SUBMIT_OUTCOME,
} from "./run/liveRunPlan.constants";
import {
  hasConnectedAgent,
  isAgentConnectionPending,
} from "./run/hasConnectedAgent";
import NoAgentRunState from "./run/NoAgentRunState";
import RunSubmitOutcomeBanner from "./run/RunSubmitOutcomeBanner";
import {
  captureUnconfirmedSubmissionScope,
  clearSubmissionInFlight,
  clearUnconfirmedSubmission,
  isSameUnconfirmedSubmissionScope,
  isSubmissionInFlight,
  markSubmissionInFlight,
  readUnconfirmedSubmission,
  subscribeUnconfirmedSubmissionStore,
  writeUnconfirmedSubmission,
} from "./run/unconfirmedSubmissionStore";
import useWorkspaceTab, {
  AGENT_VERSIONS_PARAM,
} from "./helpers/useWorkspaceTab";
import { gapsByTab, counts } from "./helpers/workspaceGaps";
import { forkEnvironment as buildFork } from "./helpers/forkEnvironment";
import { BUILD_QUESTION_COPY, WORKSPACE_COPY } from "./workspace.constants";
import { blockedReason } from "./runBlocked";
import useSimulationAccess from "../hooks/useSimulationAccess";
import BuildStoppedStrip from "./BuildStoppedStrip";
import {
  BUILD_AGENT_TYPE_PARAM,
  BUILD_PARAM,
  REPLACES_PARAM,
} from "../buildDrawer/buildDraft";
import { hostedWayFor } from "../hostedPlatforms";
import { SPECIALIZED_DESIGN_MODALITIES } from "../agentTypes";
import ReplacedEnvPrompt from "./ReplacedEnvPrompt";
import {
  HELD_FOR_CHECK_STAGE,
  buildStartTime,
  designBuildStep,
  designStartTime,
  landedOf,
  atLeastResumePoint,
  stepOfStage,
  stopSentence,
  stoppedStep,
  stoppingStep,
  tabWaits,
} from "./buildSteps";
import DesignWorkspace from "../design/DesignWorkspace";
import {
  designApproved,
  designQuestion,
  typeQuestion,
} from "../design/designQuestion";
import SourceBuilderConsole from "./sources/SourceBuilderConsole";
import SourceReviewPanel from "./sources/SourceReviewPanel";

const EXECUTION_PATTERN = {
  path: `${paths.dashboard.simulate.environments.root}/:envId/runs/:testId/:executionId`,
  end: false,
};
const SYNTHETIC_DESIGN_MODALITIES = new Set(
  SPECIALIZED_DESIGN_MODALITIES.map((item) => item.value),
);
const IMPROVEMENT_PATTERN = {
  path: `${paths.dashboard.simulate.environments.root}/:envId/improvements/:fixId`,
  end: false,
};
const COMPARE_PATTERN = {
  path: `${paths.dashboard.simulate.environments.root}/:envId/compare`,
};

// Why the platform left observability off; the Environment builds either way.
function refusalReason(refusal) {
  if (refusal.code === "agent_not_stored")
    return "the agent's code could not be read";
  if (refusal.code === "bound") {
    return "the run uses an existing agent; turn it on from the agent page";
  }
  const details =
    refusal.details && typeof refusal.details === "object"
      ? refusal.details
      : {};
  const messages = Object.values(details)
    .map((list) => (Array.isArray(list) ? list[0] : undefined))
    .filter((message) => typeof message === "string" && message);
  return messages.length
    ? messages.join("; ")
    : "the project could not be created";
}

/**
 * The environment workspace at `environments/:envId`.
 *
 * Resolves the id (an adopted client env, a harness job, or a prebuilt
 * template) and lays out the shared workspace: header, system banners, the
 * version pairing strip, the builder console on the left and the tabbed panels
 * on the right — the same composition the build page swaps in at 7/7. A deep
 * link to `runs/:testId/:executionId` renders the run detail as its own full
 * page instead (the workspace chrome is replaced by the nested Outlet).
 */
// New build on a stopped hosted build: its way and agent type, and the stopped one to replace.
function newBuildHrefFor(connector, envId) {
  const target = hostedWayFor(connector);
  if (!target) return null;
  const q = new URLSearchParams({
    [BUILD_PARAM]: target.way,
    [BUILD_AGENT_TYPE_PARAM]: target.agentType,
    [REPLACES_PARAM]: envId,
  });
  return `${paths.dashboard.simulate.environments.root}?${q}`;
}

export default function EnvironmentWorkspace() {
  const navigate = useNavigate();
  const { envId } = useParams();
  const { env, source, bootstrapState, notFound, error, refetch, chatSaving } =
    useEnvironment(envId);
  // A real (backed) env's applied evals live on the environment detail
  // (evaluations.selected), not
  // the client store — so the Evaluations tab count + the "no evals" gap must
  // read that detail, or they'd disagree with the panel and never clear after
  // an add.
  // Shares the ["harness-environment", id] cache the Evals tab already uses.
  const backed = source === "harness";
  const evalDetailQuery = useQuery(
    harnessEnvironmentQuery(envId, { enabled: backed }),
  );
  // The scenario count comes from the detail, not the client store
  // (seeded once, so it would stay at the first set of scenarios).
  const backedScenarioCount = backed
    ? evalDetailQuery.data?.overview?.scenario_count ?? undefined
    : undefined;
  // On a composition, a run of everything is the scenarios the agent can be scored on: the rest
  // need a tool no agent tool reaches, so running them costs a conversation and scores nothing.
  const unscorable = new Set(
    (evalDetailQuery.data?.composition?.alignment?.unscorable || []).map(
      (item) => item.scenario_key,
    ),
  );
  // A composition (a released environment bound to an agent) rides on `env` so the
  // alignment tab, the run picker and the run report can read it without a second fetch.
  const composition = (backed && evalDetailQuery.data?.composition) || null;
  // While the job is still deriving, the harness bootstrap is only a placeholder
  // (an endpoint-agent stub with whatever scenarios the run has emitted so far, if
  // any) — and useEnvState seeds byEnv once, so seeding it now would freeze that
  // early state in even after the real scenarios land on a later poll. Seed only
  // once the env is ready; the build view below never reads envState.
  const building = !!env && env.buildStatus === BUILD_STATUS.BUILDING;
  const buildNeedsInput = !!env && env.buildStatus === BUILD_STATUS.NEEDS_INPUT;
  const buildFailed = !!env && env.buildStatus === BUILD_STATUS.FAILED;
  const buildPausedOrFailed = buildFailed || buildNeedsInput;
  const [buildLogsOpen, setBuildLogsOpen] = useState(false);
  const [buildLogsFocusLineId, setBuildLogsFocusLineId] = useState(null);
  const [answerOpenCount, setAnswerOpenCount] = useState(0);
  const buildLogsQuery = useEnvironmentBuildLogs(envId, {
    enabled: Boolean(backed && envId && (buildLogsOpen || buildPausedOrFailed)),
    live: Boolean(building && buildLogsOpen),
  });
  const buildLog = buildLogsQuery.data ?? null;
  const openBuildLogs = (focusLineId = null) => {
    setBuildLogsFocusLineId(focusLineId || null);
    setBuildLogsOpen(true);
  };
  const { envState, patch, canRun } = useEnvState(
    envId,
    building || buildPausedOrFailed ? undefined : bootstrapState,
  );
  const { tab, setTab } = useWorkspaceTab();
  const {
    exhaustionError,
    handleError: handleCreditError,
    handleUpgradeClick,
    handleDismiss: dismissCreditBanner,
    clearError: clearCreditError,
  } = useCreditExhaustion({ feature: "hosted_harness" });
  const jobQuery = useHarnessJob(envId, { enabled: backed });
  const metadata = jobQuery.data?.job?.metadata || {};
  const design = designOf(metadata);
  const reviewId = metadata.source_review?.id || metadata.source_review_id;
  const jobStage = jobQuery.data?.status?.stage;
  // A design reports awaiting_approval for its source review and for its proposal; the review
  // is the one while its source review is still open.
  const reviewOpen =
    Boolean(reviewId) &&
    !["accepted", "cancelled", "expired"].includes(
      metadata.source_review?.state,
    );
  const designReviewStatus = metadata.design_review?.status;
  const reviewSources = metadata.review_sources || [];
  const sourcedReview =
    Boolean(reviewId) &&
    reviewSources.length > 0 &&
    !design &&
    (["reading", "awaiting_approval"].includes(designReviewStatus) ||
      (designReviewStatus === "approved" &&
        SOURCE_REVIEW_STAGES.includes(jobStage)));
  const approvedSources = sourcedReview && designReviewStatus === "approved";
  const {
    data: approvedSourceReview,
    isError: approvedSourceError,
    errorUpdateCount: approvedSourceErrorCount,
  } = useEnvironmentSourceReview(approvedSources ? reviewId : null);
  const addingSources =
    approvedSources &&
    !approvedSourceError &&
    (approvedSourceReview
      ? ["accepting", "accepted"].includes(approvedSourceReview.state) ||
        (approvedSourceReview.state === "ready" &&
          !approvedSourceReview.acceptance_error)
      : approvedSourceErrorCount === 0);
  const sourcedReady =
    sourcedReview && designReviewStatus !== "reading" && !addingSources;
  const reviewStage =
    !sourcedReview &&
    (SOURCE_REVIEW_STAGES.includes(jobStage) ||
      (jobStage === DESIGN_STATE.AWAITING_APPROVAL && reviewOpen));
  const queryClient = useQueryClient();
  const refreshAfterSourceSettle = useCallback(() => {
    queryClient.invalidateQueries({ queryKey: ["harness-job", envId] });
    queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
  }, [queryClient, envId]);
  const approvedSourceStateRef = useRef(approvedSourceReview?.state);
  useEffect(() => {
    const nextState = approvedSourceReview?.state;
    const prevState = approvedSourceStateRef.current;
    approvedSourceStateRef.current = nextState;
    if (
      approvedSources &&
      prevState &&
      nextState &&
      nextState !== prevState &&
      (prevState === "accepting" ||
        ["accepted", "cancelled", "expired"].includes(nextState))
    ) {
      refreshAfterSourceSettle();
      queryClient.invalidateQueries({ queryKey: designReviewKey(envId) });
    }
  }, [
    approvedSources,
    approvedSourceReview?.state,
    refreshAfterSourceSettle,
    queryClient,
    envId,
  ]);
  const designReviewVisible =
    Boolean(env) &&
    !metadata.customization &&
    metadata.adaptation?.mode !== "run" &&
    !(
      metadata.adaptation?.mode === "review" &&
      !metadata.adaptation_result?.composition_id
    ) &&
    ((env.awaitingApproval && !design && !reviewStage && !addingSources) ||
      sourcedReady);
  const designReviewSources = sourcedReady
    ? { reviewId, items: reviewSources }
    : null;
  const designReview = useDesignReviewController({
    envId,
    sources: designReviewSources,
    jobSourceReview: metadata.source_review,
    jobStage,
    enabled: designReviewVisible,
    onSourceSettled: refreshAfterSourceSettle,
  });
  const standaloneReviewActive = Boolean(reviewStage && reviewId);
  const standaloneSourceQuery = useEnvironmentSourceReview(
    standaloneReviewActive ? reviewId : null,
  );
  const standaloneSourceStateRef = useRef(standaloneSourceQuery.data?.state);
  useEffect(() => {
    const nextState = standaloneSourceQuery.data?.state;
    const prevState = standaloneSourceStateRef.current;
    standaloneSourceStateRef.current = nextState;
    if (
      standaloneReviewActive &&
      prevState &&
      nextState &&
      nextState !== prevState &&
      (["reading", "accepting"].includes(prevState) ||
        ["cancelled", "expired"].includes(nextState))
    ) {
      refreshAfterSourceSettle();
    }
  }, [
    standaloneReviewActive,
    standaloneSourceQuery.data?.state,
    refreshAfterSourceSettle,
  ]);
  const [standalonePanelState, setStandalonePanelState] = useState(null);
  const onStandalonePanelState = useCallback(
    (next) => setStandalonePanelState(next),
    [],
  );
  const standalonePanel =
    standalonePanelState?.reviewId === reviewId ? standalonePanelState : null;
  const standaloneSourceState = standaloneReviewActive
    ? resolveSourceReviewState({
        sourceReview: standaloneSourceQuery.data,
        sourceLoadFailed: standaloneSourceQuery.isError,
        jobSourceReview: metadata.source_review,
        jobStage,
        panelState: standalonePanel,
      })
    : null;
  const chat = useWorkspaceChat(reviewStage ? undefined : env, { source });
  // Carry any typed draft across the awaiting-approval -> live workspace transition
  // (two separate return branches mount different BuilderConsole instances).
  const consoleDraftRef = useRef({ envId, value: "" });
  if (consoleDraftRef.current.envId !== envId) {
    consoleDraftRef.current = { envId, value: "" };
  }
  const onConsoleDraftChange = (value) => {
    consoleDraftRef.current = { envId, value };
  };
  const { canRun: roleCanRun, canEdit } = useSimulationAccess();
  const registerFork = useEnvironmentsStore((s) => s.forkEnvironment);
  const selection = useScenarioSelection();
  const pendingSubmission = useRef(null);
  // { ids, trials, initialPicks, seed, request, collapsed } of the run awaiting version picks.
  const { allowed: liveViewEnabled } = useFeatureAllowed(
    CAPABILITY.SIMULATE_LIVE_VIEW,
  );
  const [runDialog, setRunDialog] = useState(null);
  const submissionEnvId = env?.id || envId;
  const currentSubmissionScope = captureUnconfirmedSubmissionScope();
  const isMountedRef = useRef(true);
  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
    };
  }, []);
  const currentSubmissionTargetRef = useRef({
    envId: submissionEnvId,
    scope: currentSubmissionScope,
  });
  currentSubmissionTargetRef.current = {
    envId: submissionEnvId,
    scope: currentSubmissionScope,
  };
  const isCurrentSubmissionTarget = (targetEnvId, targetScope) =>
    isMountedRef.current &&
    currentSubmissionTargetRef.current.envId === targetEnvId &&
    isSameUnconfirmedSubmissionScope(
      currentSubmissionTargetRef.current.scope,
      targetScope,
    );
  const unconfirmedSubmission = useSyncExternalStore(
    subscribeUnconfirmedSubmissionStore,
    () => readUnconfirmedSubmission(submissionEnvId, currentSubmissionScope),
  );
  const submissionInFlight = useSyncExternalStore(
    subscribeUnconfirmedSubmissionStore,
    () => isSubmissionInFlight(submissionEnvId, currentSubmissionScope),
  );
  const previousSubmissionEnvRef = useRef(submissionEnvId);
  useEffect(() => {
    if (
      previousSubmissionEnvRef.current &&
      submissionEnvId &&
      previousSubmissionEnvRef.current !== submissionEnvId
    ) {
      setRunDialog(null);
    }
    previousSubmissionEnvRef.current = submissionEnvId;
  }, [submissionEnvId]);
  const submitUnconfirmed = liveViewEnabled && Boolean(unconfirmedSubmission);
  const runRequests = useRef(0);
  // Wait for the harness job read to settle versioning before allowing a run.
  const versioningPending = isVersioningPending(
    source,
    env,
    jobQuery.isPending,
  );
  // Where runs go through the run plan (every harness environment, whether
  // versioning is enabled or not).
  const planned = source === "harness";
  // The review of the unsaved changes; WorkspaceDraftBar keeps it in the URL.
  const [searchParams, setSearchParams] = useSearchParams();
  const changesReviewOpen = searchParams.has("reviewChanges");
  // Set by New build on a stopped build; offers to delete the environment it replaces.
  const replacedId = searchParams.get(REPLACES_PARAM);
  const clearReplaced = useCallback(
    () =>
      setSearchParams(
        (current) => {
          const q = new URLSearchParams(current);
          q.delete(REPLACES_PARAM);
          return q;
        },
        { replace: true },
      ),
    [setSearchParams],
  );
  const runMutation = useMutation({
    meta: { errorHandled: true },
    mutationFn: async ({
      ids,
      trials,
      picks,
      seed,
      split,
      exclude,
      maxCredits,
      rerun,
      targetEnvId,
      targetScope,
      unscorableKeys,
      liveViewAtDispatch,
    }) => {
      const dispatchEnvId = targetEnvId || env.id;
      const dispatchUnscorable = unscorableKeys ?? unscorable;
      const dispatchToken = Symbol("run-submission");
      markSubmissionInFlight(dispatchEnvId, dispatchToken, targetScope);
      try {
        // Run-all names no scenarios (or only the left-out ones), so a suite past 1,000 can start; a composition
        // with unscorable cases names the rest instead. Run-all of a split sends no
        // keys: the server runs the split's.
        const leftOut = new Set(exclude || []);
        const scenarioIds =
          ids === undefined && !split && !rerun && dispatchUnscorable.size
            ? (
                await resolveScenarioSelection(dispatchEnvId, {
                  mode: "all",
                  pick: runnableScenarioKey,
                })
              ).filter(
                (key) =>
                  key && !dispatchUnscorable.has(key) && !leftOut.has(key),
              )
            : ids;
        const excludeIds =
          scenarioIds === undefined && !split && leftOut.size
            ? [...leftOut]
            : undefined;
        const selection = JSON.stringify([
          dispatchEnvId,
          scenarioIds ?? null,
          trials || 1,
          picks?.agent ?? null,
          picks?.environment ?? null,
          picks?.suite ?? null,
          seed ?? null,
          split ?? null,
          excludeIds ?? null,
          maxCredits ?? null,
          rerun ?? null,
        ]);
        if (pendingSubmission.current?.selection !== selection) {
          pendingSubmission.current = {
            envId: dispatchEnvId,
            selection,
            key: harnessIdempotencyKey(),
          };
        }
        const idempotencyKey = pendingSubmission.current.key;
        const run = await runHarnessEnvironment(
          dispatchEnvId,
          scenarioIds,
          trials || 1,
          idempotencyKey,
          picks,
          seed,
          split,
          excludeIds,
          maxCredits,
          rerun,
        );
        if (
          (liveViewAtDispatch ?? liveViewEnabled) &&
          isRunSubmitUnconfirmed(run)
        ) {
          const resolvedKey = run.idempotency_key || idempotencyKey || null;
          const record = {
            code: RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED,
            idempotencyKey: resolvedKey,
          };
          writeUnconfirmedSubmission(dispatchEnvId, record, targetScope);
          clearSubmissionInFlight(dispatchEnvId, dispatchToken, targetScope);
          return {
            run,
            idempotencyKey: resolvedKey,
            unconfirmedRecord: record,
          };
        }
        clearUnconfirmedSubmission(dispatchEnvId, targetScope, {
          expectedKey: idempotencyKey,
        });
        clearSubmissionInFlight(dispatchEnvId, dispatchToken, targetScope);
        return { run, idempotencyKey, unconfirmedRecord: null };
      } catch (err) {
        clearSubmissionInFlight(dispatchEnvId, dispatchToken, targetScope);
        throw err;
      }
    },
    onSuccess: (
      { run, idempotencyKey, unconfirmedRecord },
      { targetEnvId, targetScope },
    ) => {
      const dispatchEnvId = targetEnvId || env.id;
      const stillCurrent = isCurrentSubmissionTarget(
        dispatchEnvId,
        targetScope,
      );
      if (unconfirmedRecord) {
        if (stillCurrent) {
          findSubmittedRunMutation.reset();
        }
        return;
      }
      if (pendingSubmission.current?.key === idempotencyKey) {
        pendingSubmission.current = null;
      }
      refreshAfterRunStart(queryClient, dispatchEnvId, run.run_test_id);
      if (stillCurrent) {
        setRunDialog(null);
        navigate(
          paths.dashboard.simulate.environments.execution(
            dispatchEnvId,
            run.run_test_id,
            run.test_execution_id,
          ),
          run.job_id ? { state: { harnessJobId: run.job_id } } : undefined,
        );
      }
    },
    onError: (
      error,
      { picks, targetEnvId, targetScope, liveViewAtDispatch },
    ) => {
      const dispatchEnvId = targetEnvId || env.id;
      if (
        error?.statusCode >= 400 &&
        error.statusCode < 500 &&
        pendingSubmission.current?.envId === dispatchEnvId
      ) {
        pendingSubmission.current = null;
      }
      // The defaults moved since the dialog read them; show the current ones.
      if (error?.error === "idempotency_key_reused") {
        queryClient.invalidateQueries({
          queryKey: environmentVersionsKey(dispatchEnvId),
        });
      }
      // A check of the pair just started or failed: refresh Ready to run.
      if (
        error?.error === "pair_validating" ||
        error?.error === "pair_failed"
      ) {
        refreshReadiness(queryClient, dispatchEnvId);
      }
      if (!isCurrentSubmissionTarget(dispatchEnvId, targetScope)) {
        return;
      }
      // Inline refusal in the run plan dialog — no duplicate toast.
      if (
        picks !== undefined &&
        (inlineRunError(error) ||
          ((liveViewAtDispatch ?? liveViewEnabled) &&
            isRunNotCreatedError(error)))
      ) {
        return;
      }
      handleCreditError(error);
      enqueueSnackbar(errorMessage(error), { variant: "error" });
    },
  });
  const findSubmittedRunMutation = useMutation({
    meta: { errorHandled: true },
    mutationFn: async ({ idempotencyKey, targetEnvId, targetScope }) => {
      const found = await getRunByIdempotencyKey(targetEnvId, idempotencyKey);
      const cleared = clearUnconfirmedSubmission(targetEnvId, targetScope, {
        expectedKey: idempotencyKey,
      });
      return { found, cleared };
    },
    onSuccess: (
      { found, cleared },
      { idempotencyKey, targetEnvId, targetScope },
    ) => {
      if (pendingSubmission.current?.key === idempotencyKey) {
        pendingSubmission.current = null;
      }
      refreshAfterRunStart(queryClient, targetEnvId, found.run_test_id);
      if (cleared && isCurrentSubmissionTarget(targetEnvId, targetScope)) {
        setRunDialog(null);
        navigate(
          paths.dashboard.simulate.environments.execution(
            targetEnvId,
            found.run_test_id,
            found.test_execution_id,
          ),
        );
      }
    },
  });
  const dispatchRun = (params) =>
    runMutation.mutate({
      ...params,
      targetEnvId: env.id,
      targetScope: captureUnconfirmedSubmissionScope(),
      unscorableKeys: new Set(unscorable),
      liveViewAtDispatch: liveViewEnabled,
    });
  const dispatchFindSubmittedRun = (idempotencyKey) =>
    findSubmittedRunMutation.mutate({
      idempotencyKey,
      targetEnvId: submissionEnvId,
      targetScope: captureUnconfirmedSubmissionScope(),
    });
  const runMatchesCurrent =
    Boolean(runMutation.variables) &&
    isCurrentSubmissionTarget(
      runMutation.variables.targetEnvId,
      runMutation.variables.targetScope,
    );
  const runPendingForCurrent =
    (runMutation.isPending && runMatchesCurrent) ||
    (liveViewEnabled && submissionInFlight);
  const runErrorForCurrent = runMatchesCurrent ? runMutation.error : null;
  const findMatchesCurrent =
    Boolean(findSubmittedRunMutation.variables) &&
    isCurrentSubmissionTarget(
      findSubmittedRunMutation.variables.targetEnvId,
      findSubmittedRunMutation.variables.targetScope,
    );
  const findPendingForCurrent =
    findSubmittedRunMutation.isPending && findMatchesCurrent;
  const findErrorForCurrent = findMatchesCurrent
    ? findSubmittedRunMutation.error
    : null;
  const lockedRepeats =
    env?.benchmarkRelease?.isLocked && env?.benchmarkRelease?.repeats > 0
      ? env.benchmarkRelease.repeats
      : null;
  // With versioning on, a run first asks which versions to use; a re-run
  // pre-selects the versions it ran with.
  // The open plan's scenarios, as ticked in its list or in the scenarios table; both read them from here.
  const setRunPlanKeys = (ids, exclude) =>
    setRunDialog((open) => open && { ...open, ids, exclude });
  const startRun = (
    ids,
    trials = 1,
    { initialPicks, seed, exclude, maxCredits, rerun } = {},
  ) => {
    if (submitUnconfirmed || runPendingForCurrent) return;
    const effectiveTrials = lockedRepeats ?? trials;
    if (source !== "harness") {
      navigate(runSimulationTarget(env));
      return;
    }
    if (versioningPending) return;
    runMutation.reset();
    findSubmittedRunMutation.reset();
    runRequests.current += 1;
    setRunDialog({
      ids,
      exclude,
      trials: effectiveTrials,
      initialPicks,
      seed,
      maxCredits,
      rerun,
      request: runRequests.current,
    });
  };
  // The table's Run with a plan already open only changes its scenarios; a re-run (with its own picks) starts anew.
  const startRunFromTab = (ids, trials, options = {}) => {
    if (runDialog && !options.initialPicks) {
      setRunPlanKeys(ids, options.exclude);
      openRunPlan();
      return;
    }
    startRun(ids, trials, options);
  };
  // Opens the run plan, or expands it when collapsed; never starts a run.
  const openRunPlan = () => {
    if ((submitUnconfirmed || runPendingForCurrent) && !runDialog) return;
    if (!runDialog) {
      startRun(undefined, 1);
      return;
    }
    runRequests.current += 1;
    const request = runRequests.current;
    setRunDialog((open) => open && { ...open, request, collapsed: false });
  };
  // Only one drawer shows at a time: the run plan waits as its tab, and comes back when the review closes if the
  // review folded it.
  const [reviewFoldedPlan, setReviewFoldedPlan] = useState(false);
  const openReview = () => {
    setReviewFoldedPlan(Boolean(runDialog && !runDialog.collapsed));
    setRunDialog((open) => open && { ...open, collapsed: true });
    setSearchParams(
      (current) => {
        const next = new URLSearchParams(current);
        next.set("reviewChanges", "1");
        return next;
      },
      { replace: true },
    );
  };
  // The review closes from its own drawer: on that close, bring back the plan it folded.
  const reviewWasOpen = useRef(changesReviewOpen);
  useEffect(() => {
    const closed = reviewWasOpen.current && !changesReviewOpen;
    reviewWasOpen.current = changesReviewOpen;
    if (!closed) return;
    if (reviewFoldedPlan)
      setRunDialog((open) => open && { ...open, collapsed: false });
    setReviewFoldedPlan(false);
  }, [changesReviewOpen, reviewFoldedPlan]);
  const fixChat = useFixInChat(env?.id, {
    enabled: source === "harness" && Boolean(env?.versioning?.enabled),
    turns: chat.turns,
    locked: !roleCanRun,
    onOpenPlan: openRunPlan,
  });
  const executionMatch = useMatch(EXECUTION_PATTERN);
  // Keyed by the re-run's versions and seed, which it reads only when it mounts.
  const executionLimits = {
    callTimeoutSeconds:
      evalDetailQuery.data?.settings?.agent?.config
        ?.voice_call_timeout_seconds ?? null,
    jobMaxDurationSeconds:
      evalDetailQuery.data?.contract?.end_conditions?.max_duration_seconds ??
      env?.endConditions?.max_duration_seconds ??
      null,
    maxTurns:
      evalDetailQuery.data?.contract?.end_conditions?.max_turns ??
      env?.endConditions?.max_turns ??
      null,
  };
  const runDialogEl = runDialog && (
    <RunDialog
      key={JSON.stringify([runDialog.initialPicks, runDialog.seed])}
      open
      env={composition ? { ...env, composition } : env}
      scenarioIds={runDialog.ids}
      excludeIds={runDialog.exclude}
      unscorableKeys={[...unscorable]}
      trials={runDialog.trials || 1}
      // The detail the Evaluations tab reads, so an evaluation added from the plan shows in it at once.
      evaluations={
        backed ? evalDetailQuery.data?.evaluations?.selected : envState?.evals
      }
      suggestedEvaluations={
        backed ? evalDetailQuery.data?.evaluations?.suggested : undefined
      }
      onScenarioIdsChange={setRunPlanKeys}
      onTrialsChange={(trials) =>
        setRunDialog((open) => open && { ...open, trials })
      }
      initialPicks={runDialog.initialPicks}
      initialSeed={runDialog.seed}
      initialMaxCredits={runDialog.maxCredits}
      onClose={() => {
        setRunDialog(null);
      }}
      onOpenAgentVersions={() => {
        setRunDialog(null);
        setTab("overview", { [AGENT_VERSIONS_PARAM]: "open" });
      }}
      // The Contract tab lists each worker with its tools; the plan folds to its edge tab, picks kept.
      onViewWorkers={
        executionMatch
          ? undefined
          : () => {
              setTab("contract");
              setRunDialog((open) => open && { ...open, collapsed: true });
            }
      }
      // The run page has no builder chat; the workspace page does.
      onGoToChat={
        executionMatch
          ? () => navigate(paths.dashboard.simulate.environments.detail(env.id))
          : undefined
      }
      onReviewChanges={executionMatch ? undefined : openReview}
      request={runDialog.request}
      overBeside={changesReviewOpen}
      collapsed={Boolean(runDialog.collapsed)}
      onCollapsedChange={(collapsed) =>
        setRunDialog((open) => open && { ...open, collapsed })
      }
      onSubmit={(
        _overrides,
        ids,
        resolved,
        seed,
        split,
        exclude,
        submittedTrials,
        maxCredits,
      ) =>
        dispatchRun({
          ids,
          exclude,
          trials: lockedRepeats ?? submittedTrials ?? runDialog.trials,
          // Pin what the user reviewed, even if the server defaults move.
          picks: resolved,
          seed,
          split,
          maxCredits,
          rerun: runDialog.rerun,
        })
      }
      submitting={runPendingForCurrent}
      error={runErrorForCurrent}
      submitOutcome={unconfirmedSubmission}
      onFindSubmittedRun={dispatchFindSubmittedRun}
      findingSubmittedRun={findPendingForCurrent}
      findSubmittedRunError={findErrorForCurrent}
      onOpenRunsTab={() => {
        setRunDialog(null);
        if (executionMatch) {
          navigate(
            `${paths.dashboard.simulate.environments.detail(env.id)}?tab=runs`,
          );
        } else {
          setTab("runs");
        }
      }}
      canEdit={canEdit}
      liveViewEnabled={liveViewEnabled}
      executionLimits={executionLimits}
    />
  );

  // While the job is still deriving, this page IS the build experience: the same
  // milestone poll the /build page used, now keyed off the resolved env id. The
  // env, the pipeline and the hero all read one shared ["harness-job", envId]
  // query, so a stage landing flips buildStatus building→ready and swaps the body
  // in place — no adopt hand-off, and a refresh mid-build resumes here.
  const progress = useBuildProgress({
    envId,
    agentRef: env?.name,
    enabled: building || buildFailed,
    mockMode: false,
  });
  // Real derived world from the running job's stage outputs (never the MOCK_WORLD
  // overlay) — the sandbox hero shows real tools/rules/tables as they land, a
  // neutral skeleton before.
  const derivedWorld = stageOutputsToWorld(progress.job?.stage_outputs || []);

  const buildStage = jobQuery.data?.status?.stage;
  const jobStatus = jobQuery.data?.status;
  const jobEvents = jobQuery.data?.events;
  const readsAgent = !design && !env?.designApproved;
  const stopping = building && Boolean(jobStatus?.cancel_requested_at);
  // A design build reports no job stages; it advances by its own design steps.
  const liveStep =
    design && building
      ? designBuildStep(jobQuery.data?.conversation, {
          resumed: Boolean(design.resume_from),
        })
      : stopping
        ? stoppingStep({
            events: jobEvents,
            outputs: jobQuery.data?.stage_outputs,
            designApproved: Boolean(env?.designApproved),
          })
        : building
          ? atLeastResumePoint(
              stepOfStage(buildStage, { readsAgent }),
              jobStatus,
            )
          : null;
  const stopStep = buildPausedOrFailed
    ? stoppedStep(jobStatus, {
        events: jobEvents,
        outputs: jobQuery.data?.stage_outputs,
        designApproved: Boolean(env?.designApproved),
        metadata,
      })
    : null;
  const stoppedCopy = stopStep?.held
    ? CONSOLE_COPY.stoppedUnstarted
    : CONSOLE_COPY.stopped;
  const buildVersions = useEnvironmentVersions(envId, {
    enabled: backed && building && Boolean(env?.versioning?.enabled),
  });
  const stoppedNudges = useNudges(envId, {
    enabled:
      backed && Boolean(stopStep) && Boolean(env?.versioning?.nudges_enabled),
  });
  const pendingOffer = stoppedNudges.data?.pendingEnvironment;
  const newerOffer = pendingOffer?.facts?.firstBuild ? pendingOffer : null;
  const landed = landedOf(env, liveStep || stopStep, {
    versions:
      Boolean(stopStep) ||
      Boolean(buildVersions.data && !buildVersions.data.empty),
  });
  const waitsByTab = liveStep
    ? tabWaits(liveStep, { landed })
    : stopStep
      ? tabWaits(stopStep, {
          stopped: true,
          reason: stopSentence(jobStatus, stopStep),
          landed,
        })
      : {};
  const buildStartedAt = design
    ? (design.resume_from &&
        jobStatus?.stage !== "queued" &&
        jobStatus?.attempt_started_at) ||
      designStartTime(jobQuery.data?.conversation)
    : buildStartTime(jobStatus, {
        events: jobEvents,
        approvedAt: env?.designApproved
          ? jobQuery.data?.job?.metadata?.design_review?.approved_at
          : null,
      });
  const liveStepNo = liveStep?.no;
  useEffect(() => {
    if (building && (buildStage || liveStepNo))
      queryClient.invalidateQueries({
        queryKey: harnessEnvironmentKey(envId),
      });
  }, [building, buildStage, liveStepNo, envId, queryClient]);
  // A design (environment-releases.md §7.9) has its own steps: a sealed design offers the
  // prebuilt environment's options. It has no agent of its own, so it doesn't run from here.
  const designJob = design ? jobQuery.data : null;
  // A completed design shows no progress, so no padded, bordered band either.
  const designPanel =
    designJob && designJob.status?.stage !== "completed" ? (
      <Box sx={{ px: 2, pt: 1.5, borderBottom: 1, borderColor: "divider" }}>
        <DesignProgress
          job={designJob.job}
          conversation={designJob.conversation}
          stage={designJob.status?.stage}
          failure={
            designJob.status?.failure ?? designJob.status?.public_failure
          }
        />
      </Box>
    ) : null;
  const usageLimit = jobQuery.data?.usage_limit;
  // An adaptation is followed here as a job; once it finishes, the environment is the
  // composition it made, so the page moves there (the job itself has no details to load).
  const automaticRun = jobQuery.data?.job?.metadata?.adaptation?.mode === "run";
  const inspectingAdaptation =
    automaticRun && searchParams.get("view") === "adaptation";
  const compositionId =
    jobQuery.data?.job?.metadata?.adaptation_result?.composition_id;
  const automaticRunStarted = automaticRunOutcome(jobQuery.data) === "started";
  useEffect(() => {
    if (inspectingAdaptation) return;
    if (
      compositionId &&
      compositionId !== envId &&
      (!automaticRun || automaticRunStarted)
    ) {
      queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
      navigate(
        automaticRun
          ? paths.dashboard.simulate.environments.workspaceTab(
              compositionId,
              "runs",
            )
          : paths.dashboard.simulate.environments.detail(compositionId),
        { replace: true },
      );
    } else if (automaticRun && searchParams.get("tab") !== "runs") {
      navigate(
        paths.dashboard.simulate.environments.workspaceTab(envId, "runs"),
        { replace: true },
      );
    }
  }, [
    automaticRun,
    automaticRunStarted,
    queryClient,
    compositionId,
    envId,
    navigate,
    inspectingAdaptation,
    searchParams,
  ]);
  const hadRemoteUsageLimit = useRef(false);
  useEffect(() => {
    if (usageLimit) {
      if (!hadRemoteUsageLimit.current) {
        hadRemoteUsageLimit.current = true;
        handleCreditError(usageLimit);
      }
    } else if (hadRemoteUsageLimit.current) {
      hadRemoteUsageLimit.current = false;
      clearCreditError();
    }
  }, [usageLimit, handleCreditError, clearCreditError]);
  const creditBanner = (
    <CreditExhaustionBanner
      error={exhaustionError}
      onUpgrade={handleUpgradeClick}
      onDismiss={dismissCreditBanner}
      sx={{ mx: 2, mt: 2 }}
    />
  );

  const refusal = jobQuery.data?.job?.metadata?.observability_refusal;
  const refusalLine =
    refusal && typeof refusal === "object" && !Array.isArray(refusal) ? (
      <Alert severity="warning" role="status" sx={{ mx: 2, mt: 2 }}>
        {`Observability was not turned on: ${refusalReason(refusal)}`}
      </Alert>
    ) : null;

  const improvementMatch = useMatch(IMPROVEMENT_PATTERN);
  const compareMatch = useMatch(COMPARE_PATTERN);

  // A message another page left for the builder (Add cases on the launch form):
  // pinned once the chat is mounted, then dropped so a reload doesn't pin it again.
  const location = useLocation();
  const builderMessage = location.state?.builderMessage;
  const chatMounted = !!env && !executionMatch && !improvementMatch;
  useEffect(() => {
    if (!builderMessage || !chatMounted) return;
    injectComposerScaffold(builderMessage);
    navigate(`${location.pathname}${location.search}`, { replace: true, state: null });
  }, [builderMessage, chatMounted, location.pathname, location.search, navigate]);

  // Automatic preparation belongs to the existing Runs table. Until the
  // execution exists, it reads the job; it must never invent an execution ID.
  if (inspectingAdaptation) {
    return (
      <ReviewTheDesign
        jobId={envId}
        job={jobQuery.data}
        chat={chat}
        automatic
      />
    );
  }
  // Adapt to my agent opens its design at once, before the job has anything else to show;
  // nothing is built until it's approved, so the build stage never shows.
  if (
    jobQuery.data?.job?.metadata?.adaptation?.mode === "review" &&
    !compositionId
  ) {
    return <ReviewTheDesign jobId={envId} job={jobQuery.data} chat={chat} />;
  }
  // A copy of a ready environment is designed in the chat and sealed as a ready environment
  // of its own; it is followed here until then and has no environment details to load.
  if (jobQuery.data?.job?.metadata?.customization) {
    return <CustomizeTheCopy jobId={envId} job={jobQuery.data} chat={chat} />;
  }

  if (notFound) {
    return (
      <Box sx={{ p: 2 }}>
        <EmptyState
          icon="solar:danger-triangle-linear"
          title={WORKSPACE_COPY.notFound.title}
          body={WORKSPACE_COPY.notFound.body}
          action={
            <Button
              variant="contained"
              color="primary"
              size="small"
              onClick={() =>
                navigate(paths.dashboard.simulate.environments.root)
              }
            >
              {WORKSPACE_COPY.notFound.action}
            </Button>
          }
        />
      </Box>
    );
  }

  // Resolve failed for a reason other than a clean 404 (server/network error):
  // a recoverable error state with a retry, never a silent blank.
  if (error) {
    return (
      <Box sx={{ p: 2 }}>
        <EmptyState
          icon="solar:danger-triangle-linear"
          title={WORKSPACE_COPY.loadError.title}
          body={WORKSPACE_COPY.loadError.body}
          action={
            <Stack direction="row" spacing={1}>
              <Button
                variant="outlined"
                size="small"
                onClick={() => refetch?.()}
              >
                {WORKSPACE_COPY.loadError.retry}
              </Button>
              <Button
                variant="contained"
                color="primary"
                size="small"
                onClick={() =>
                  navigate(paths.dashboard.simulate.environments.root)
                }
              >
                {WORKSPACE_COPY.notFound.action}
              </Button>
            </Stack>
          }
        />
      </Box>
    );
  }

  if (automaticRun) {
    if (!env) return <LoadingScreen />;
    const pending = adaptationRun(jobQuery.data);
    const pendingEnv = {
      ...env,
      buildingLabel:
        pending.runState === "booting" ? pending.statusLabel : undefined,
      buildingTooltip: pending.statusReason,
      status: pending.runState === "booting" ? "building" : pending.runState,
      buildStatus: ["failed", "cancelled"].includes(pending.runState)
        ? "failed"
        : "building",
      awaitingApproval: false,
      adaptationJobId: envId,
      platform: {},
    };
    const pendingState = { ...envState, runs: [pending] };
    return (
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          height: "100%",
          minHeight: 0,
        }}
      >
        <WorkspaceHeader
          env={pendingEnv}
          envState={pendingState}
          canRun={false}
          runBlockedReason={pending.statusReason}
          locked
          backed
        />
        {jobQuery.error && (
          <Alert
            severity="warning"
            action={
              <Button variant="outlined"
                color="inherit"
                size="small"
                onClick={() => jobQuery.refetch()}
              >
                Try again
              </Button>
            }
          >
            {
              "Couldn't refresh this run's status. The job continues on the server."
            }
          </Alert>
        )}
        <Box sx={{ flex: 1, minHeight: 0 }}>
          <WorkspacePanels
            env={pendingEnv}
            envState={pendingState}
            tab="runs"
            onTabChange={setTab}
            locked
            buildMode
            tabWaits={Object.fromEntries(
              ["overview", "world", "scenarios", "evals"].map((id) => [
                id,
                { phase: "adaptation" },
              ]),
            )}
          />
        </Box>
      </Box>
    );
  }

  // Still resolving the id. Until the job loads the page can't tell a build
  // from a built environment, so it shows the app's loader (the same one the
  // route shows while its code loads), never a blank page or a flash of
  // "not found". A build's layout also waits for its job, which says whether it
  // is a design.
  if (
    !env ||
    (backed && (building || buildPausedOrFailed) && jobQuery.isPending)
  ) {
    return <LoadingScreen />;
  }

  if (
    (env?.awaitingApproval && !design && !reviewStage && !addingSources) ||
    sourcedReady
  ) {
    return (
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          height: "100%",
          minHeight: 0,
        }}
      >
        <WorkspaceHeader
          env={withReviewHeaderStatus(env, designReview.state)}
          envState={envState}
          canRun={false}
          runBlockedReason={designReview.state.runBlockedReason}
          locked
        />
        {creditBanner}
        <Box sx={{ flex: 1, minHeight: 0 }}>
          <ChatSplitPane
            chat={({ collapse, open, collapseRef }) => (
              <BuilderConsole
                turns={chat.turns}
                running={false}
                onSend={chat.send}
                onStop={chat.stop}
                canStop={false}
                frozen
                frozenReason={designReview.state.chatBlockedMessage}
                initialDraft={consoleDraftRef.current.value}
                onDraftChange={onConsoleDraftChange}
                emptyMessage={designReview.state.chatBlockedMessage}
                answerWithOptions={chat.answerWithOptions}
                onCollapse={collapse}
                collapseRef={collapseRef}
                active={open}
              />
            )}
          >
            <DesignReviewStage
              key={env.id}
              envId={env.id}
              sources={designReviewSources}
              controller={designReview}
            />
          </ChatSplitPane>
        </Box>
      </Box>
    );
  }

  const stage = jobQuery.data?.status?.stage;
  // The backend's own design state, when it sends one, wins over the conversation.
  const designState = Object.values(DESIGN_STATE).includes(stage)
    ? stage
    : null;
  const question = design && designQuestion(designJob?.conversation);
  const typeAsk = design && typeQuestion(designJob?.conversation);
  const awaiting = designState
    ? designState === DESIGN_STATE.AWAITING_APPROVAL
    : Boolean(question);
  // The builder drafts the design before it asks for approval; nothing is
  // built until the person approves it, so this is not a build yet. A resumed
  // design may already be approved in its checkpoint, so it keeps the build view.
  const conversation = designJob?.conversation;
  // Waiting with no proposal to show yet still reads as the design page.
  const drafting = designState
    ? building && !question && !reviewStage
    : Boolean(design) &&
      !design.resume_from &&
      building &&
      !reviewStage &&
      !question &&
      !designApproved(conversation) &&
      !designProgress(conversation).has("approved");
  // Once approved, a design builds like any other build: the strip above the tabs.
  const designBuilds =
    Boolean(design) && building && !question && !drafting && !reviewStage;
  // A template-seeded env stays locked until forked: the version pin is
  // read-only, the header overflow is hidden and Overview offers Fork instead.
  const locked = source === "client" && !!envState.seededFromTemplate;
  const benchmarkLocked = Boolean(env?.benchmarkRelease?.isLocked);
  const syntheticDesign = Boolean(
    design && SYNTHETIC_DESIGN_MODALITIES.has(design.modality),
  );
  const designFailureCode =
    jobStatus?.failure?.code ?? jobStatus?.public_failure?.code ?? null;
  const designFailedContinuable =
    buildFailed &&
    jobStatus?.stage !== "canceled" &&
    jobStatus?.state !== "canceled" &&
    CONTINUABLE_DESIGN_CODES.includes(designFailureCode);
  const hasSourceReview = Boolean(
    metadata.design_source_selection ||
      metadata.design_source_pin ||
      metadata.source_review_id ||
      metadata.source_review?.id,
  );
  const syntheticDesignAttachable =
    backed &&
    Boolean(jobQuery.data) &&
    syntheticDesign &&
    !metadata.adaptation &&
    !benchmarkLocked &&
    !hasSourceReview &&
    !reviewStage &&
    designFailedContinuable &&
    canEdit &&
    !locked;
  const handleSyntheticDesignSend = async (text, files = []) => {
    const trimmedText = (text || "").trim();
    if (!files?.length && !designFailedContinuable) return chat.send(text);
    if (files?.length && !syntheticDesignAttachable) return chat.send(text);
    try {
      const uploaded = files?.length
        ? await Promise.all(
            files.map((file) => uploadHarnessDesignDocument(file)),
          )
        : [];
      const documentIds = uploaded.map((doc) => doc?.id).filter(Boolean);
      const names = (files || []).map((file) => file.name).join(", ");
      const message = [
        trimmedText,
        names ? `Attached samples: ${names}` : "",
      ]
        .filter(Boolean)
        .join("\n");
      const continuePayload = {
        idempotency_key: harnessIdempotencyKey(),
        ...(documentIds.length ? { document_ids: documentIds } : {}),
      };
      const continued =
        documentIds.length || designFailedContinuable
          ? await continueHarnessDesign(envId, continuePayload)
          : null;
      if (continued?.job?.job_id && continued.job.job_id !== envId) {
        const nextJobId = continued.job.job_id;
        if (message) {
          try {
            await sendHarnessConversationMessage(nextJobId, {
              content: message,
              client_request_id: harnessIdempotencyKey(),
              kind: "user_message",
              payload: {},
            });
          } catch (sendErr) {
            enqueueSnackbar(errorMessage(sendErr), { variant: "error" });
          }
        }
        queryClient.invalidateQueries({ queryKey: ["harness-jobs"] });
        navigate(paths.dashboard.simulate.environments.detail(nextJobId));
        return undefined;
      }
      queryClient.invalidateQueries({ queryKey: ["harness-job", envId] });
      if (message) return chat.send(message);
      return undefined;
    } catch (uploadErr) {
      enqueueSnackbar(errorMessage(uploadErr), { variant: "error" });
      return undefined;
    }
  };
  // Still deriving OR terminally failed: the workspace header over the two-pane
  // build stage (console + hero/pipeline). A failed build keeps this layout —
  // the chat stays usable and the pipeline shows which stage failed — but the
  // hero animation freezes and the header reads "Failed" (LivePill), rather than
  // a dead-end error page. Run is gated off and Fork is hidden (locked) until it
  // goes Live, at which point buildStatus flips and the branch below takes over.
  if (
    (building || buildFailed) &&
    (!backed || reviewStage || (design && !designBuilds))
  ) {
    const buildingEnv = {
      ...env,
      name: evalDetailQuery.data?.overview?.name || metadata.name || env.name,
    };
    // Until the design is approved nothing is built, so Cancel names the design.
    buildingEnv.beforeDesignApproval =
      Boolean(design) && (reviewStage || Boolean(question) || drafting);
    return (
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          height: "100%",
          minHeight: 0,
        }}
      >
        <WorkspaceHeader
          env={
            standaloneSourceState
              ? withReviewHeaderStatus(buildingEnv, standaloneSourceState)
              : awaiting
                ? {
                    ...buildingEnv,
                    buildingLabel: "Awaiting approval",
                    buildingTooltip: "Review and approve to continue.",
                    awaitingApproval: true,
                  }
                : reviewStage &&
                    !reviewId &&
                    (buildingEnv.status === ENV_STATUS.AWAITING_APPROVAL ||
                      buildingEnv.awaitingApproval)
                  ? {
                      ...buildingEnv,
                      status: ENV_STATUS.BUILDING,
                      awaitingApproval: false,
                      buildingLabel: WORKSPACE_COPY.buildingLabel,
                      buildingTooltip: WORKSPACE_COPY.buildingTooltip,
                    }
                  : // The pill says Designing only when the backend says so; until then it reads Building.
                    designState === DESIGN_STATE.DESIGNING
                    ? {
                        ...buildingEnv,
                        buildingLabel: STATUS_META.designing.label,
                        buildingTooltip: WORKSPACE_COPY.designingTooltip,
                      }
                    : buildingEnv
          }
          envState={envState}
          canRun={false}
          runBlockedReason={
            standaloneSourceState
              ? standaloneSourceState.runBlockedReason
              : buildFailed
                ? WORKSPACE_COPY.failedTooltip
                : WORKSPACE_COPY.buildingTooltip
          }
          locked
          backed={backed}
          allowBuildRename={Boolean(design)}
        />
        {creditBanner}
        {refusalLine}
        {question ||
        drafting ||
        (reviewId && reviewStage) ||
        (design && buildFailed) ? (
          <DesignWorkspace
            envId={envId}
            chat={chat}
            canEdit={canEdit}
            canAttach={syntheticDesignAttachable}
            onSend={
              syntheticDesignAttachable ? handleSyntheticDesignSend : undefined
            }
            question={question}
            typeAsk={typeAsk || null}
            drafting={drafting}
            progress={designPanel}
            requirements={design?.requirements}
            modality={design?.modality}
            sourceReviewId={reviewId}
            designBuild={Boolean(design)}
            reviewChatEmpty={standaloneSourceState?.chatEmptyMessage}
            reviewChatFrozenReason={standaloneSourceState?.chatFrozenReason}
            agent={
              metadata.agent_definition_id && metadata.agent_version_id
                ? {
                    definitionId: metadata.agent_definition_id,
                    versionId: metadata.agent_version_id,
                  }
                : null
            }
            review={
              reviewId && reviewStage ? (
                <SourceReviewPanel
                  compact
                  reviewId={reviewId}
                  ownerId={envId}
                  canEdit={canEdit}
                  defaultPersonalDataMode={design?.personal_data_mode}
                  acceptLabel={
                    design
                      ? "Approve sources and design environment"
                      : "Approve sources and start build"
                  }
                  onApprovalStateChange={onStandalonePanelState}
                  serverApplying={Boolean(
                    metadata.source_review?.applying ||
                      jobStage === APPLYING_SOURCES_STAGE,
                  )}
                  onAccepted={() => jobQuery.refetch()}
                  onCancelled={refreshAfterSourceSettle}
                  onDismiss={() =>
                    navigate(paths.dashboard.simulate.environments.root)
                  }
                />
              ) : null
            }
          />
        ) : (
          <>
            {!design && designPanel}
            <Box sx={{ flex: 1, minHeight: 0, overflow: "hidden" }}>
              <BuildingStage
                progress={progress}
                design={design}
                conversation={designJob?.conversation}
                chat={chat}
                env={env}
                envState={envState}
                patch={patch}
                primed={false}
                source={env.name}
                world={derivedWorld}
              />
            </Box>
          </>
        )}
      </Box>
    );
  }

  // A deep-linked run detail is its own full page: the workspace chrome (header,
  // builder console, tab rail) makes way for the run view, matching the designer
  // — a run opens as a page, not a body swapped inside the tabbed workspace. The
  // env is already resolved above, so the nested Outlet still receives it via
  // context and RunDetail owns the viewport (its own header + Test-runs tabs).
  // A fix (improvement) and a run comparison open as their own full pages too.
  if (improvementMatch || compareMatch) {
    return (
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          height: "100%",
          minHeight: 0,
        }}
      >
        <Suspense fallback={<LoadingScreen />}>
          <Outlet context={{ env, envState, backed }} />
        </Suspense>
      </Box>
    );
  }

  if (executionMatch) {
    if (liveViewEnabled) {
      if (
        isAgentConnectionPending({
          backed,
          jobData: jobQuery.data,
          detailLoading: evalDetailQuery.isLoading,
        })
      ) {
        return <LoadingScreen />;
      }
      if (
        !hasConnectedAgent({
          env,
          envState,
          backed,
          jobData: jobQuery.data,
          detailData: evalDetailQuery.data,
        })
      ) {
        return <NoAgentRunState envId={env.id} />;
      }
    }
    return (
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          height: "100%",
          minHeight: 0,
        }}
      >
        {/* A client/template env (no backend) can still reach this route — e.g.
            the `?mockRuns=1` QA switch mints run history for any env. `env`
            alone doesn't say whether a backend exists, so `backed` (same
            `source === "harness"` test WorkspacePanels/EvalsStep use) rides
            along the same context route, so RunDetail can gate the real API
            picker on it. Its own Suspense lets the dialog close while the
            lazy run page loads. */}
        {submitUnconfirmed && !runDialog && (
          <Box sx={{ px: 2, pt: 1.5 }}>
            <RunSubmitOutcomeBanner
              unconfirmedSubmission={unconfirmedSubmission}
              findingSubmittedRun={findPendingForCurrent}
              findSubmittedRunError={findErrorForCurrent}
              onFindSubmittedRun={dispatchFindSubmittedRun}
              onOpenRunsTab={() => {
                navigate(
                  `${paths.dashboard.simulate.environments.detail(env.id)}?tab=runs`,
                );
              }}
            />
          </Box>
        )}
        <Suspense fallback={<LoadingScreen />}>
          <Outlet
            context={{
              env: composition ? { ...env, composition } : env,
              envState,
              backed,
              onStartRun: submitUnconfirmed ? undefined : startRun,
              trialsInPlan: planned,
              runStarting: runPendingForCurrent || submitUnconfirmed,
              creditBanner,
            }}
          />
        </Suspense>
        {runDialogEl}
      </Box>
    );
  }

  const activeTab = tab;
  // `extra` and `opts` ride through to setTab, e.g. a replacing navigation.
  const onTabChange = (id, extra, opts) => setTab(id, extra, opts);

  const onFork = () => {
    const fork = buildFork(env, envState, new Date().toISOString());
    registerFork(env.id, fork);
    navigate(paths.dashboard.simulate.environments.detail(fork.env.id));
  };

  // A backed env's run gate reads the server scenario count minus unscorable cases,
  // not the seeded client list, which keeps the count from first load.
  const runnableScenarioCount =
    backedScenarioCount != null
      ? Math.max(0, backedScenarioCount - unscorable.size)
      : null;
  const unconnectedBenchmark = isBenchmarkAwaitingAgent(env);
  const runnable =
    !unconnectedBenchmark &&
    roleCanRun &&
    canRunHeader(
      source,
      env,
      runnableScenarioCount != null
        ? !!envState.agent && runnableScenarioCount > 0
        : canRun,
      { versioningPending },
    );
  const runReason = (reason) =>
    roleCanRun ? reason : WORKSPACE_COPY.viewer.run;

  // A scenario selection on the Scenarios tab owns the primary Run — the header
  // yields its Run/Repeats while one is active ("one primary at a time").
  const selectionActive = (selection.count ?? selection.ids.length) > 0;

  const envLive = env.buildStatus === BUILD_STATUS.READY;
  const attachable =
    backed &&
    jobQuery.data &&
    !design &&
    !metadata.adaptation &&
    !benchmarkLocked &&
    envLive &&
    canEdit &&
    !locked;
  const WorkspaceConsole = attachable ? SourceBuilderConsole : BuilderConsole;

  // The tab count, the "no evals" gap and the Runs summary read the
  // applied eval set. For a backed env that set is the detail's
  // evaluations.selected
  // (what the Evals panel shows), not the client store — so overlay it here so
  // the badge, the gap and the Runs summary all match the panel and clear
  // after an add. Scenarios/runs keep their existing sources.
  const backedSelected = evalDetailQuery.data?.evaluations?.selected;
  const serverEnvState =
    backed && Array.isArray(backedSelected)
      ? { ...envState, evals: backedSelected }
      : envState;

  // A rename writes the fresh detail back into the detail cache, but `env` here
  // is derived from the job poll (name from job metadata), so it would keep the
  // old name in the header. Overlay the detail's name for a backed env so a
  // rename shows
  // everywhere the moment it lands, not only in the Settings field.
  const backedName = evalDetailQuery.data?.overview?.name;
  const renamed = Boolean(env && backed && backedName);
  const addingApprovedSources =
    addingSources && approvedSourceReview?.state !== "accepted";
  const waitingForCapacity =
    building &&
    !stopping &&
    jobStatus?.capacity_queue?.state === "waiting_for_capacity";
  const displayEnv =
    renamed || composition || designJob || addingSources || waitingForCapacity
      ? {
          ...env,
          ...(renamed ? { name: backedName } : {}),
          ...(composition ? { composition } : {}),
          ...(waitingForCapacity
            ? {
                status: ENV_STATUS.WAITING_FOR_CAPACITY,
                statusLabel: STATUS_META.waiting_for_capacity.label,
                statusTooltip: waitingCapacityTooltip(
                  jobStatus?.capacity_queue?.reason,
                ),
              }
            : {}),
          ...(addingSources
            ? {
                status: addingApprovedSources
                  ? ENV_STATUS.ADDING_SOURCES
                  : ENV_STATUS.BUILDING,
                awaitingApproval: false,
                statusTooltip: addingApprovedSources
                  ? WORKSPACE_COPY.addingSourcesTooltip
                  : WORKSPACE_COPY.buildingTooltip,
              }
            : {}),
          // Built by the builder from a design: it has no agent of its own.
          // Its suite, once built, is what an agent is fitted and adapted to.
          ...(designJob && !designBuilds
            ? {
                fromDesign: true,
                suiteId: metadata.design_result?.suite?.id || null,
              }
            : {}),
        }
      : env;
  // rl-access and the lock routes exist only with versioning on (they 404 otherwise). The drawer,
  // the header button and Training runs share it; rl-access itself says whether RL can train here.
  const rlOn = backed && !locked && Boolean(displayEnv?.versioning?.enabled);
  // Until the build is ready nothing can lock, so RL shows but stays disabled.
  const rlBlockedReason = rlNotReadyReason(displayEnv?.buildStatus);

  // Overview summary tiles need the detail's real counts: the job poll (which
  // drives
  // env/envState here) carries the scenarios list but not the eval or run
  // counts. Reuse the detail already fetched above rather than a second read.
  const backedDetail = evalDetailQuery.data;
  const overviewCounts =
    backed && backedDetail
      ? {
          scenarios:
            backedDetail.overview?.scenario_count ??
            backedDetail.scenarios?.length,
          evaluations:
            backedDetail.overview?.evaluations_count ??
            backedDetail.evaluations?.selected?.length,
          runs: backedDetail.overview?.runs_count,
          hardRules: backedDetail.contract?.hard_constraints?.length,
        }
      : undefined;
  // Real world content for the Overview (stores/amendments/dependencies),
  // so those cards render live data and an honest empty state instead of the
  // fixture. Undefined for a non-backed env.
  const overviewWorld =
    backed && backedDetail
      ? {
          stores: backedDetail.world?.stores ?? [],
          amendments: backedDetail.contract?.amendments ?? [],
          dependencies: backedDetail.contract?.dependencies ?? [],
          runtimeDependencies:
            backedDetail.contract?.runtime_dependencies ?? [],
        }
      : undefined;
  // Real capability-graph branches for a backed env: tools names,
  // real_use_cases (flows), world.personas names, hard_constraints (guardrails).
  // A branch with nothing in it is left out of the graph, never filled with a
  // fixture.
  const graphData =
    backed && backedDetail
      ? {
          tools: (backedDetail.contract?.tools ?? [])
            .map((t) => t?.name)
            .filter(Boolean),
          flows: backedDetail.contract?.real_use_cases ?? [],
          personas: (backedDetail.world?.personas ?? [])
            .map((p) => p?.name)
            .filter(Boolean),
          guardrails: backedDetail.contract?.hard_constraints ?? [],
        }
      : undefined;

  const contractScenarios =
    backed && Array.isArray(backedDetail?.scenarios)
      ? backedDetail.scenarios.map(toScenarioRow)
      : undefined;

  const contractChat =
    backed && !chat.frozen && !benchmarkLocked
      ? {
          send: chat.send,
          busy: Boolean(
            chat.running ||
              chat.inFlight ||
              chat.waiting ||
              chat.draftsBlocked ||
              chatSaving,
          ),
          live: envLive,
        }
      : null;

  // A backed env's tabs all read the detail. Until it lands, or if it fails,
  // the job poll alone would fill them with a guessed channel, no agent, zero
  // counts and sample cards, so the tab area waits for it or offers a retry.
  const detailFailed = backed && !backedDetail && evalDetailQuery.isError;
  const detailLoading = backed && !backedDetail && !detailFailed;
  // Run needs the details too: without them the page can't show what a run
  // would test against, so it waits for them like the tabs do.
  const detailBlock = detailFailed
    ? WORKSPACE_COPY.runBlocked.detailFailed
    : detailLoading
      ? WORKSPACE_COPY.runBlocked.detailLoading
      : null;

  const workspaceContent = detailFailed ? (
    <EmptyState
      icon="solar:danger-triangle-linear"
      title={WORKSPACE_COPY.detailError.title}
      body={WORKSPACE_COPY.detailError.body}
      action={
        // While the retry is in flight the query is no longer in error,
        // so the loading state below takes over from this one.
        <Button
          variant="outlined"
          size="small"
          onClick={() => evalDetailQuery.refetch()}
        >
          {WORKSPACE_COPY.detailError.retry}
        </Button>
      }
    />
  ) : detailLoading ? (
    <LoadingScreen />
  ) : (
    <WorkspacePanels
      env={displayEnv}
      envState={envState}
      serverEnvState={serverEnvState}
      patch={patch}
      tab={activeTab}
      onTabChange={onTabChange}
      locked={locked}
      backed={source === "harness"}
      onFork={onFork}
      gapsByTab={gapsByTab(env, serverEnvState)}
      counts={counts(serverEnvState, backedScenarioCount)}
      overviewCounts={overviewCounts}
      overviewWorld={overviewWorld}
      graphData={graphData}
      contractChat={contractChat}
      contractScenarios={contractScenarios}
      rlTraining={rlOn}
      tabWaits={waitsByTab}
      onStartRun={startRunFromTab}
      runDialogOpen={Boolean(runDialog) && !runDialog.collapsed}
      runPlan={
        runDialog ? { keys: runDialog.ids, exclude: runDialog.exclude } : null
      }
      trialsInPlan={planned}
      onRunPlanKeysChange={setRunPlanKeys}
      canRun={runnable && !runPendingForCurrent && !submitUnconfirmed}
      runBlockedReason={runReason(
        (submitUnconfirmed && LIVE_RUN_PLAN_COPY.submitUnconfirmedBlocked) ||
          (unconnectedBenchmark && BENCHMARK_COPY.connectAgentToRun) ||
          blockedReason(
            envState,
            env,
            backed,
            runMutation.isPending,
            backedScenarioCount,
          ),
      )}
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
      <ReplacedEnvPrompt
        replacedId={replacedId}
        currentId={envId}
        onDone={clearReplaced}
      />
      <WorkspaceHeader
        env={displayEnv}
        envState={envState}
        canRun={
          !designJob &&
          !building &&
          !buildPausedOrFailed &&
          runnable &&
          !runPendingForCurrent &&
          !submitUnconfirmed &&
          !detailBlock
        }
        runBlockedReason={runReason(
          (designJob && WORKSPACE_COPY.designTooltip) ||
            (addingApprovedSources && WORKSPACE_COPY.addingSourcesTooltip) ||
            (displayEnv?.status === ENV_STATUS.READING &&
              WORKSPACE_COPY.readingTooltip) ||
            (building && WORKSPACE_COPY.buildingTooltip) ||
            (buildNeedsInput && WORKSPACE_COPY.needsInputTooltip) ||
            (buildFailed && WORKSPACE_COPY.failedTooltip) ||
            (submitUnconfirmed &&
              LIVE_RUN_PLAN_COPY.submitUnconfirmedBlocked) ||
            detailBlock ||
            (unconnectedBenchmark && BENCHMARK_COPY.connectAgentToRun) ||
            blockedReason(
              envState,
              env,
              backed,
              runPendingForCurrent,
              backedScenarioCount,
            ),
        )}
        locked={locked}
        backed={source === "harness"}
        onReviewChanges={openReview}
        onFork={onFork}
        // Where runs go through the plan, Run brings back an open plan as it was left instead of starting it over.
        onStartRun={planned ? openRunPlan : startRun}
        trialsInPlan={planned}
        onOpenBuildLog={backed ? () => openBuildLogs(null) : undefined}
        buildLogMeta={
          displayEnv?.defaultVersion?.label ||
          backedDetail?.default_version?.label ||
          undefined
        }
        selectionActive={selectionActive}
        rlTraining={rlOn}
        rlBlockedReason={rlBlockedReason}
        scenarioCount={
          backedScenarioCount != null
            ? Math.max(0, backedScenarioCount - unscorable.size)
            : undefined
        }
      />
      {creditBanner}
      {refusalLine}
      {submitUnconfirmed && !runDialog && (
        <Box sx={{ px: 2, pt: 1.5 }}>
          <RunSubmitOutcomeBanner
            unconfirmedSubmission={unconfirmedSubmission}
            findingSubmittedRun={findPendingForCurrent}
            findSubmittedRunError={findErrorForCurrent}
            onFindSubmittedRun={dispatchFindSubmittedRun}
            onOpenRunsTab={() => {
              setTab("runs");
            }}
          />
        </Box>
      )}
      {building && (
        <BuildStrip
          name={displayEnv.name}
          step={liveStep}
          stopping={stopping}
          startedAt={buildStartedAt}
          attempt={jobStatus?.attempt}
          readsAgent={readsAgent}
          brief={design?.requirements}
          capacityQueue={jobStatus?.capacity_queue ?? null}
          onOpenLogs={backed ? () => openBuildLogs(null) : undefined}
          heldFor={
            buildStage === HELD_FOR_CHECK_STAGE
              ? metadata.agent_check_hold?.version_label || ""
              : undefined
          }
        />
      )}
      {building && sourcedReview && (
        <Box sx={{ px: 2 }}>
          <ReviewSources
            envId={env.id}
            reviewId={reviewId}
            items={reviewSources}
            canEdit={canEdit}
            waiting={designReviewStatus !== "approved"}
            listOnly
          />
        </Box>
      )}
      {stopStep && (
        <BuildStoppedStrip
          envId={envId}
          status={jobStatus}
          publicFailure={jobStatus?.public_failure}
          onAnswer={() => setAnswerOpenCount((n) => n + 1)}
          step={stopStep}
          counts={{
            tools: backedDetail?.contract?.tools?.length || 0,
            tables: backedDetail?.world?.tables?.length || 0,
            scenarios: backedDetail?.overview?.scenario_count || 0,
          }}
          credits={jobQuery.data?.consumption?.ai_credits ?? undefined}
          readsAgent={readsAgent}
          designApproved={Boolean(env.designApproved)}
          agentId={displayEnv.testSubject?.id}
          buildLog={buildLog}
          onOpenLogs={
            backed
              ? () => openBuildLogs(firstErrorOf(buildLog)?.line?.id || null)
              : undefined
          }
          newerOffer={newerOffer}
          providerImport={
            backedDetail?.settings?.agent?.mode === "provider_import"
          }
          newBuildHref={newBuildHrefFor(
            backedDetail?.settings?.agent?.connector,
            envId,
          )}
        />
      )}
      {!designBuilds && designPanel}

      {!detailLoading && !detailFailed && (
        <>
          <VersionBar
            env={env}
            envState={envState}
            building={building}
            onHistory={(kind) => setTab("versions", { kind })}
            action={
              <WorkspaceDraftBar
                env={env}
                busy={Boolean(chat.running || chat.draftsBlocked || chatSaving)}
                canEdit={canEdit && !locked}
                onOpenTab={setTab}
                rebuilding={chat.rebuildHold}
                onReview={openReview}
              />
            }
          />
          <AgentMoveBanner
            env={env}
            onOpenAgentVersions={() =>
              setTab("overview", { [AGENT_VERSIONS_PARAM]: "open" })
            }
          />
          <ContinueFixingBanner ready={envLive} />
        </>
      )}

      {/* A template-seeded env is read-only until forked — the banner states the
          lock and offers the fork. */}
      {locked && <TemplateLockBanner onFork={onFork} />}

      <Box sx={{ flex: 1, minHeight: 0 }}>
        {benchmarkLocked ? (
          <Box
            sx={{
              display: "flex",
              flexDirection: "column",
              height: "100%",
              minWidth: 0,
              minHeight: 0,
              bgcolor: "background.paper",
              overflow: "hidden",
            }}
          >
            {workspaceContent}
          </Box>
        ) : (
          <ChatSplitPane
            busy={
              chat.running || chat.inFlight || chat.waiting || chat.nudgePending
            }
            openKey={
              fixChat.activeId ||
              (answerOpenCount ? `answer-${answerOpenCount}` : null)
            }
            chat={({ collapse, open, collapseRef }) => (
              <WorkspaceConsole
                key={envId}
                {...(attachable ? { envId } : {})}
                {...(syntheticDesignAttachable ? { canAttach: true } : {})}
                turns={fixChat.turns}
                running={chat.running}
                onSend={
                  syntheticDesignAttachable
                    ? handleSyntheticDesignSend
                    : chat.send
                }
                onStop={chat.stop}
                canStop={chat.canStop}
                working={chat.working}
                stopping={chat.stopping}
                // A design build is steered from its chat while it builds.
                frozen={(!envLive && !designBuilds) || chat.frozen}
                frozenReason={
                  !envLive && !designBuilds
                    ? buildPausedOrFailed
                      ? stoppedCopy
                      : addingApprovedSources
                        ? REVIEW_COPY.chatByState.addingSources
                        : displayEnv?.status === ENV_STATUS.READING
                          ? WORKSPACE_COPY.readingTooltip
                          : BUILD_QUESTION_COPY.composerBuildFrozen
                    : chat.frozenReason
                }
                preComposer={
                  chat.buildInProgressNotice && !envLive ? (
                    <Alert
                      severity="info"
                      data-testid="build-in-progress-notice"
                    >
                      {chat.buildInProgressNotice}
                    </Alert>
                  ) : undefined
                }
                unavailable={chat.unavailable}
                initialDraft={consoleDraftRef.current.value}
                onDraftChange={onConsoleDraftChange}
                emptyMessage={
                  !envLive && !designBuilds
                    ? buildPausedOrFailed
                      ? stoppedCopy
                      : addingApprovedSources
                        ? REVIEW_COPY.chatByState.addingSources
                        : displayEnv?.status === ENV_STATUS.READING
                          ? WORKSPACE_COPY.readingTooltip
                          : buildStage === HELD_FOR_CHECK_STAGE
                            ? CONSOLE_COPY.emptyHeld
                            : CONSOLE_COPY.emptyBuilding
                    : undefined
                }
                answerWithOptions={chat.answerWithOptions}
                onCollapse={collapse}
                collapseRef={collapseRef}
                active={open}
              />
            )}
          >
            {workspaceContent}
          </ChatSplitPane>
        )}
      </Box>
      {runDialogEl}
      {rlOn && !rlBlockedReason && <RlTrainingDrawer env={displayEnv} />}
      {backed && (
        <LogsDrawer
          open={buildLogsOpen}
          onClose={() => setBuildLogsOpen(false)}
          log={buildLog}
          loading={buildLogsQuery.isLoading}
          error={buildLogsQuery.error}
          onRetry={buildLogsQuery.refetch}
          retrying={Boolean(buildLogsQuery.isFetching)}
          title={buildLog?.title || "Build log"}
          subtitle={
            buildLog?.live || building
              ? "Live while it builds"
              : "The last build of this environment"
          }
          focusLineId={buildLogsFocusLineId}
          emptyText="No build log recorded for this environment yet."
          onDownload={buildLog ? buildLogsQuery.download : undefined}
          onLoadMore={
            buildLogsQuery.hasMore ? buildLogsQuery.loadMore : undefined
          }
          loadingMore={Boolean(buildLogsQuery.loadingMore)}
        />
      )}
    </Box>
  );
}

// Mirror the module-level scenario selection into component state so the header
// yields its primary Run to the Scenarios tab's selection bar while rows are
// checked (selectionActive). The bus fires the current value on subscribe.
function useScenarioSelection() {
  const [selection, setSelection] = useState({
    ids: [],
    rows: [],
    count: 0,
    all: false,
  });
  useEffect(() => subscribeScenarioSelection(setSelection), []);
  return selection;
}
