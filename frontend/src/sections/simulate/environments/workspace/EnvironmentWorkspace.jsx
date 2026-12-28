import { Suspense, useState } from "react";
import { Box } from "@mui/material";
import { useNavigate, useParams, useMatch, Outlet } from "react-router-dom";

import { paths } from "src/routes/paths";
import { useQuery } from "@tanstack/react-query";
import {
  isVersioningPending,
  harnessEnvironmentQuery,
  useHarnessJob,
  designOf,
} from "src/api/simulate-environments/environment";
import { useWorkspaceChat } from "src/api/simulate-environments/workspaceChat";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { CreditExhaustionBanner } from "src/components/CreditExhaustionBanner";
import { LoadingScreen } from "src/components/loading-screen";

import { useBuildProgress } from "../buildEnvironment/buildProgress";
import { getBuilderMode } from "../buildEnvironment/console/builderModeBus";
import {
  clearScenarioSelection,
  getScenarioSelection,
} from "../buildEnvironment/console/scenarioSelectionBus";
import { useEnvironmentsStore } from "../store/useEnvironmentsStore";
import { useEnvState } from "../store/envState";
import { BUILD_STATUS, ENV_STATUS } from "../myEnvironments.constants";
import ReviewTheDesign from "./adaptation/ReviewTheDesign";
import CustomizeTheCopy from "./customize/CustomizeTheCopy";
import WorkspaceHeader from "./WorkspaceHeader";
import { REVIEW_COPY } from "./designReview/designReview.constants";
import { withReviewHeaderStatus } from "./designReview/designReview.utils";
import ReturnToTopicBanner from "./ReturnToTopicBanner";
import TemplateLockBanner from "./TemplateLockBanner";
import RlTrainingDrawer from "./rl/RlTrainingDrawer";
import rlNotReadyReason from "./rl/rlNotReadyReason";
import useFixInChat from "./run/readiness/useFixInChat";
import {
  hasConnectedAgent,
  isAgentConnectionPending,
} from "./run/hasConnectedAgent";
import NoAgentRunState from "./run/NoAgentRunState";
import useWorkspaceTab from "./helpers/useWorkspaceTab";
import { forkEnvironment as buildFork } from "./helpers/forkEnvironment";
import useWorkspaceEnvironment from "./useWorkspaceEnvironment";
import { WORKSPACE_COPY } from "./workspace.constants";
import useSimulationAccess from "../hooks/useSimulationAccess";
import AutomaticRunPage from "./shell/AutomaticRunPage";
import BuildLogsDrawer from "./shell/BuildLogsDrawer";
import BuildStatusStrips from "./shell/BuildStatusStrips";
import DesignBuildStage from "./shell/DesignBuildStage";
import DesignProgressPanel from "./shell/DesignProgressPanel";
import DesignReviewPane from "./shell/DesignReviewPane";
import LiveHeader from "./shell/LiveHeader";
import ObservabilityRefusalAlert from "./shell/ObservabilityRefusalAlert";
import ReplacedEnvironmentOffer from "./shell/ReplacedEnvironmentOffer";
import UnconfirmedRunBanner from "./shell/UnconfirmedRunBanner";
import VersionBanners from "./shell/VersionBanners";
import WorkspaceChatPane from "./shell/WorkspaceChatPane";
import WorkspaceColumn from "./shell/WorkspaceColumn";
import WorkspaceLoadError from "./shell/WorkspaceLoadError";
import WorkspaceNotFound from "./shell/WorkspaceNotFound";
import WorkspaceRunDialog from "./shell/WorkspaceRunDialog";
import WorkspaceTabContent from "./shell/WorkspaceTabContent";
import { designStageOf } from "./shell/designStage";
import { designBuildHeader, liveEnvironment } from "./shell/headerEnvironment";
import {
  COMPARE_PATTERN,
  EXECUTION_PATTERN,
  IMPROVEMENT_PATTERN,
} from "./shell/routePatterns";
import { runGatesOf } from "./shell/runGates";
import useAdaptationHandoff from "./shell/useAdaptationHandoff";
import useBuilderMessage from "./shell/useBuilderMessage";
import useBuildLogs from "./shell/useBuildLogs";
import useBuildSteps from "./shell/useBuildSteps";
import useConsoleDraft from "./shell/useConsoleDraft";
import useRunPlan from "./shell/useRunPlan";
import useSourceReviewStage from "./shell/useSourceReviewStage";
import useWorkspaceCredits from "./shell/useWorkspaceCredits";

/**
 * The environment workspace at `environments/:envId`.
 *
 * Resolves the id (an adopted client env, a harness job, or a prebuilt
 * template) and lays out the shared workspace: header, system banners, the
 * version pairing strip, the builder console on the left and the tabbed panels
 * on the right — the same composition the build page swaps in at 7/7. A deep
 * link to `runs/:testId/:executionId` renders the run detail as its own full
 * page instead (the workspace chrome is replaced by the nested Outlet).
 *
 * It stays mounted while the page moves between those views and the tabs, so
 * what has to survive that (the run plan, a run being sent, the build log
 * drawer, the chat draft) is held here through the hooks it calls.
 */
export default function EnvironmentWorkspace() {
  const navigate = useNavigate();
  const { envId } = useParams();
  const { env, source, bootstrapState, notFound, error, refetch, chatSaving } =
    useWorkspaceEnvironment(envId);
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
  const backedDetail = evalDetailQuery.data;
  // On a composition, a run of everything is the scenarios the agent can be scored on: the rest
  // need a tool no agent tool reaches, so running them costs a conversation and scores nothing.
  const unscorable = new Set(
    (backedDetail?.composition?.alignment?.unscorable || []).map(
      (item) => item.scenario_key,
    ),
  );
  // A composition (a released environment bound to an agent) rides on `env` so the
  // alignment tab, the run picker and the run report can read it without a second fetch.
  const composition = (backed && backedDetail?.composition) || null;
  const boundEnv = composition ? { ...env, composition } : env;
  // While the job is still deriving, the harness bootstrap is only a placeholder
  // (an endpoint-agent stub with whatever scenarios the run has emitted so far, if
  // any) — and useEnvState seeds byEnv once, so seeding it now would freeze that
  // early state in even after the real scenarios land on a later poll. Seed only
  // once the env is ready; the build view below never reads envState.
  const building = !!env && env.buildStatus === BUILD_STATUS.BUILDING;
  const buildNeedsInput = !!env && env.buildStatus === BUILD_STATUS.NEEDS_INPUT;
  const buildFailed = !!env && env.buildStatus === BUILD_STATUS.FAILED;
  const buildPausedOrFailed = buildFailed || buildNeedsInput;
  const [answerOpenCount, setAnswerOpenCount] = useState(0);
  const buildLogs = useBuildLogs(envId, {
    backed,
    building,
    stopped: buildPausedOrFailed,
  });
  const { envState, patch, canRun } = useEnvState(
    envId,
    building || buildPausedOrFailed ? undefined : bootstrapState,
  );
  const { setTab } = useWorkspaceTab();
  const jobQuery = useHarnessJob(envId, { enabled: backed });
  const job = jobQuery.data;
  const jobStage = job?.status?.stage;
  const metadata = job?.job?.metadata || {};
  const design = designOf(metadata);
  const credits = useWorkspaceCredits(job?.usage_limit);
  const review = useSourceReviewStage({ envId, env, metadata, jobStage });
  const { reviewStage, addingSources, addingApprovedSources, designReview } =
    review;
  const chat = useWorkspaceChat(reviewStage ? undefined : env, {
    source,
    getBuilderMode,
    getScenarioSelection,
    clearScenarioSelection,
  });
  const consoleDraft = useConsoleDraft(envId);
  const { canRun: roleCanRun, canEdit } = useSimulationAccess();
  const registerFork = useEnvironmentsStore((s) => s.forkEnvironment);
  const { allowed: liveViewEnabled } = useFeatureAllowed(
    CAPABILITY.SIMULATE_LIVE_VIEW,
  );
  // Wait for the harness job read to settle versioning before allowing a run.
  const versioningPending = isVersioningPending(
    source,
    env,
    jobQuery.isPending,
  );
  const runPlan = useRunPlan({
    env,
    envId,
    source,
    unscorable,
    liveViewEnabled,
    versioningPending,
    onCreditError: credits.handleCreditError,
  });
  const fixChat = useFixInChat(env?.id, {
    enabled: source === "harness" && Boolean(env?.versioning?.enabled),
    turns: chat.turns,
    locked: !roleCanRun,
    onOpenPlan: runPlan.openRunPlan,
  });
  const executionMatch = useMatch(EXECUTION_PATTERN);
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
  const steps = useBuildSteps(envId, {
    env,
    backed,
    job,
    building,
    buildPausedOrFailed,
  });
  const { automaticRun, inspectingAdaptation, compositionId } =
    useAdaptationHandoff(envId, job);
  const improvementMatch = useMatch(IMPROVEMENT_PATTERN);
  const compareMatch = useMatch(COMPARE_PATTERN);
  useBuilderMessage(!!env && !executionMatch && !improvementMatch);

  const creditBanner = (
    <CreditExhaustionBanner
      error={credits.exhaustionError}
      onUpgrade={credits.handleUpgradeClick}
      onDismiss={credits.dismissCreditBanner}
      sx={{ mx: 2, mt: 2 }}
    />
  );

  // Automatic preparation belongs to the existing Runs table. Until the
  // execution exists, it reads the job; it must never invent an execution ID.
  if (inspectingAdaptation) {
    return <ReviewTheDesign jobId={envId} job={job} chat={chat} automatic />;
  }
  // Adapt to my agent opens its design at once, before the job has anything else to show;
  // nothing is built until it's approved, so the build stage never shows.
  if (metadata.adaptation?.mode === "review" && !compositionId) {
    return <ReviewTheDesign jobId={envId} job={job} chat={chat} />;
  }
  // A copy of a ready environment is designed in the chat and sealed as a ready environment
  // of its own; it is followed here until then and has no environment details to load.
  if (metadata.customization) {
    return <CustomizeTheCopy jobId={envId} job={job} chat={chat} />;
  }

  if (notFound) return <WorkspaceNotFound />;
  if (error) return <WorkspaceLoadError onRetry={refetch} />;

  if (automaticRun) {
    if (!env) return <LoadingScreen />;
    return (
      <AutomaticRunPage
        envId={envId}
        env={env}
        envState={envState}
        jobQuery={jobQuery}
      />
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

  if (review.designReviewShown) {
    return (
      <WorkspaceColumn>
        <WorkspaceHeader
          env={withReviewHeaderStatus(env, designReview.state)}
          envState={envState}
          canRun={false}
          runBlockedReason={designReview.state.runBlockedReason}
          locked
        />
        {creditBanner}
        <DesignReviewPane
          envId={env.id}
          chat={chat}
          sources={review.designReviewSources}
          controller={designReview}
          consoleDraft={consoleDraft}
        />
      </WorkspaceColumn>
    );
  }

  // A design (environment-releases.md §7.9) has its own steps: a sealed design offers the
  // prebuilt environment's options. It has no agent of its own, so it doesn't run from here.
  const designJob = design ? job : null;
  const designStage = designStageOf({
    design,
    conversation: designJob?.conversation,
    stage: jobStage,
    building,
    reviewStage,
  });
  const { designBuilds } = designStage;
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
    const header = designBuildHeader({
      env,
      name: backedDetail?.overview?.name || metadata.name,
      isDesign: Boolean(design),
      stage: designStage,
      review,
      buildFailed,
    });
    return (
      <WorkspaceColumn>
        <WorkspaceHeader
          env={header.env}
          envState={envState}
          canRun={false}
          runBlockedReason={header.runBlockedReason}
          locked
          backed={backed}
          allowBuildRename={Boolean(design)}
        />
        {creditBanner}
        <ObservabilityRefusalAlert refusal={metadata.observability_refusal} />
        <DesignBuildStage
          envId={envId}
          env={env}
          envState={envState}
          patch={patch}
          chat={chat}
          jobQuery={jobQuery}
          progress={progress}
          review={review}
          question={designStage.question}
          typeAsk={designStage.typeAsk}
          drafting={designStage.drafting}
          buildFailed={buildFailed}
        />
      </WorkspaceColumn>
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
      <WorkspaceColumn>
        {/* A topic's page leads to the Epoch that tried a fix for it. */}
        {improvementMatch && (
          <ReturnToTopicBanner
            environmentId={env?.id}
            buildStatus={env?.buildStatus}
            status={env?.status}
          />
        )}
        <Box
          sx={{
            display: "flex",
            flexDirection: "column",
            flex: 1,
            minHeight: 0,
          }}
        >
          <Suspense fallback={<LoadingScreen />}>
            <Outlet context={{ env, envState, backed }} />
          </Suspense>
        </Box>
      </WorkspaceColumn>
    );
  }

  const { submission } = runPlan;
  // The open plan carries the same notice itself.
  const runUnconfirmed = submission.submitUnconfirmed && !runPlan.runDialog;
  // One key under one root on a run's page and over the tabs, so an open plan
  // keeps its picks when the page moves between them.
  const runDialog = (
    <WorkspaceRunDialog
      key="run-plan"
      env={boundEnv}
      envState={envState}
      detail={backedDetail}
      backed={backed}
      unscorable={unscorable}
      liveViewEnabled={liveViewEnabled}
      runPlan={runPlan}
    />
  );

  if (executionMatch) {
    if (liveViewEnabled) {
      if (
        isAgentConnectionPending({
          backed,
          jobData: job,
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
          jobData: job,
          detailData: backedDetail,
        })
      ) {
        return <NoAgentRunState envId={env.id} />;
      }
    }
    return (
      <WorkspaceColumn>
        {/* A client/template env (no backend) can still reach this route — e.g.
            the `?mockRuns=1` QA switch mints run history for any env. `env`
            alone doesn't say whether a backend exists, so `backed` (same
            `source === "harness"` test WorkspacePanels/EvalsStep use) rides
            along the same context route, so RunDetail can gate the real API
            picker on it. Its own Suspense lets the dialog close while the
            lazy run page loads. */}
        {runUnconfirmed && (
          <UnconfirmedRunBanner
            submission={submission}
            onOpenRunsTab={() => {
              navigate(
                `${paths.dashboard.simulate.environments.detail(env.id)}?tab=runs`,
              );
            }}
          />
        )}
        <Suspense fallback={<LoadingScreen />}>
          <Outlet
            context={{
              env: boundEnv,
              envState,
              backed,
              onStartRun: submission.submitUnconfirmed
                ? undefined
                : runPlan.startRun,
              trialsInPlan: runPlan.planned,
              runStarting:
                submission.runPendingForCurrent || submission.submitUnconfirmed,
              creditBanner,
            }}
          />
        </Suspense>
        {runDialog}
      </WorkspaceColumn>
    );
  }

  // A template-seeded env stays locked until forked: the version pin is
  // read-only, the header overflow is hidden and Overview offers Fork instead.
  const locked = source === "client" && !!envState.seededFromTemplate;
  const onFork = () => {
    const fork = buildFork(env, envState, new Date().toISOString());
    registerFork(env.id, fork);
    navigate(paths.dashboard.simulate.environments.detail(fork.env.id));
  };

  const benchmarkLocked = Boolean(env?.benchmarkRelease?.isLocked);
  const envLive = env.buildStatus === BUILD_STATUS.READY;
  const canAttachSources = Boolean(
    backed &&
      job &&
      !design &&
      !metadata.adaptation &&
      !benchmarkLocked &&
      envLive &&
      canEdit &&
      !locked,
  );
  const displayEnv = liveEnvironment(env, {
    job,
    backedName: backed ? backedDetail?.overview?.name : undefined,
    composition,
    building,
    stopping: steps.stopping,
    addingSources,
    addingApprovedSources,
    designBuilds,
  });
  // rl-access and the lock routes exist only with versioning on (they 404 otherwise). The drawer,
  // the header button and Training runs share it; rl-access itself says whether RL can train here.
  const rlOn = backed && !locked && Boolean(displayEnv?.versioning?.enabled);
  // Until the build is ready nothing can lock, so RL shows but stays disabled.
  const rlBlockedReason = rlNotReadyReason(displayEnv?.buildStatus);

  const detailFailed = backed && !backedDetail && evalDetailQuery.isError;
  const detailLoading = backed && !backedDetail && !detailFailed;
  const runGates = runGatesOf({
    source,
    env,
    envState,
    shownStatus: displayEnv?.status,
    canRun,
    roleCanRun,
    versioningPending,
    // The scenario count comes from the detail, not the client store
    // (seeded once, so it would stay at the first set of scenarios).
    scenarioCount: backed
      ? backedDetail?.overview?.scenario_count ?? undefined
      : undefined,
    unscorableCount: unscorable.size,
    submission,
    fromDesign: Boolean(designJob),
    addingApprovedSources,
    building,
    buildNeedsInput,
    buildFailed,
    detailFailed,
    detailLoading,
  });

  const workspaceContent = (
    <WorkspaceTabContent
      env={env}
      displayEnv={displayEnv}
      envState={envState}
      patch={patch}
      backed={backed}
      detailQuery={evalDetailQuery}
      locked={locked}
      chat={chat}
      chatSaving={chatSaving}
      waitsByTab={steps.waitsByTab}
      rlOn={rlOn}
      runPlan={runPlan}
      runGate={runGates.tabs}
      onFork={onFork}
    />
  );

  return (
    <WorkspaceColumn>
      <ReplacedEnvironmentOffer currentId={envId} />
      <LiveHeader
        env={displayEnv}
        envState={envState}
        canRun={runGates.header.canRun}
        runBlockedReason={runGates.header.reason}
        locked={locked}
        backed={backed}
        onReviewChanges={runPlan.openReview}
        onFork={onFork}
        // Where runs go through the plan, Run brings back an open plan as it was left instead of starting it over.
        onStartRun={runPlan.planned ? runPlan.openRunPlan : runPlan.startRun}
        trialsInPlan={runPlan.planned}
        onOpenBuildLog={
          backed ? () => buildLogs.openBuildLogs(null) : undefined
        }
        buildLogMeta={
          displayEnv?.defaultVersion?.label ||
          backedDetail?.default_version?.label ||
          undefined
        }
        rlTraining={rlOn}
        rlBlockedReason={rlBlockedReason}
        scenarioCount={runGates.runnableScenarioCount ?? undefined}
      />
      {creditBanner}
      <ObservabilityRefusalAlert refusal={metadata.observability_refusal} />
      {runUnconfirmed && (
        <UnconfirmedRunBanner
          submission={submission}
          onOpenRunsTab={() => {
            setTab("runs");
          }}
        />
      )}
      <BuildStatusStrips
        envId={envId}
        env={displayEnv}
        backed={backed}
        building={building}
        job={job}
        detail={backedDetail}
        steps={steps}
        review={review}
        buildLogs={buildLogs}
        onAnswer={() => setAnswerOpenCount((n) => n + 1)}
      />
      {!designBuilds && <DesignProgressPanel designJob={designJob} />}

      {!detailLoading && !detailFailed && (
        <VersionBanners
          env={env}
          envState={envState}
          chat={chat}
          chatSaving={chatSaving}
          locked={locked}
          onReview={runPlan.openReview}
        />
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
          <WorkspaceChatPane
            envId={envId}
            chat={chat}
            fixChat={fixChat}
            answerOpenCount={answerOpenCount}
            canAttachSources={canAttachSources}
            envLive={envLive}
            steeredBuild={designBuilds}
            frozenCopy={
              buildPausedOrFailed
                ? steps.stoppedCopy
                : addingApprovedSources
                  ? REVIEW_COPY.chatByState.addingSources
                  : displayEnv?.status === ENV_STATUS.READING
                    ? WORKSPACE_COPY.readingTooltip
                    : null
            }
            buildStage={jobStage}
            consoleDraft={consoleDraft}
          >
            {workspaceContent}
          </WorkspaceChatPane>
        )}
      </Box>
      {runDialog}
      {rlOn && !rlBlockedReason && (
        <RlTrainingDrawer env={displayEnv} detailRead={evalDetailQuery} />
      )}
      {backed && <BuildLogsDrawer buildLogs={buildLogs} building={building} />}
    </WorkspaceColumn>
  );
}
