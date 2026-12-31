import { AGENT_TYPES } from "src/utils/agentTypes";
import {
  benchmarkReleaseFromApi,
  upstreamUpdateFromApi,
} from "src/api/harness/publicBenchmarks.adapters";
import { environmentName, HARNESS_STAGE, terminalStages } from "./harnessJob";
import { runStateFor } from "./runLifecycle";
import {
  AWAITING_APPROVAL_STAGE,
  AWAITING_USER_INPUT_STAGE,
  READING_SOURCES_STAGE,
  APPLYING_SOURCES_STAGE,
  SOURCE_READ_FAILED_STAGE,
  SOURCE_NEEDS_REPAIR_STAGE,
  SOURCE_REVIEW_STAGES,
  ENV_STATUS,
  BUILD_STATUS,
  DESIGN_READING,
  DESIGN_STATE,
  NOT_PROVIDED,
} from "./environmentStatus";

// ALK reports the transports it detected in the source under
// credentials.detected_connectors (see `agentTypeIcon` in harnessShared). A
// voice agent that also serves HTTP lists both, so a voice transport wins.
export const VOICE_CONNECTORS = [
  "livekit",
  "vapi",
  "retell",
  "twilio",
  "pipecat",
];

const FINALIZING_STAGES = new Set([
  HARNESS_STAGE.FINALIZING,
  HARNESS_STAGE.CLEANING_UP,
]);

export const SOURCE_LED_STAGES = new Set([
  READING_SOURCES_STAGE,
  APPLYING_SOURCES_STAGE,
  SOURCE_READ_FAILED_STAGE,
  SOURCE_NEEDS_REPAIR_STAGE,
]);

const SOURCE_ENV_STATUSES = new Set([
  ENV_STATUS.READING_SOURCES,
  ENV_STATUS.APPLYING_SOURCES,
  ENV_STATUS.ADDING_SOURCES,
  ENV_STATUS.SOURCE_FAILED,
  ENV_STATUS.NEEDS_REVIEW,
]);

const STAGE_LED_STAGES = new Set([
  ...FINALIZING_STAGES,
  HARNESS_STAGE.CANCELED,
  HARNESS_STAGE.WAITING_FOR_CAPACITY,
  AWAITING_APPROVAL_STAGE,
  AWAITING_USER_INPUT_STAGE,
]);

// The harness pipeline reports fine-grained stages; the table only needs the
// states its status pill knows. "failed" is a real failure, "canceled" is the
// user's own cancel, cleanup reads as finalizing, and every stage before the
// terminal ones is still assembling the environment. A finished build is Ready,
// never Completed: more simulations can always run in it (PRD §7.1).
export const stageToStatus = (stage) => {
  if (stage === READING_SOURCES_STAGE) return ENV_STATUS.READING_SOURCES;
  if (stage === APPLYING_SOURCES_STAGE) return ENV_STATUS.APPLYING_SOURCES;
  if (stage === SOURCE_READ_FAILED_STAGE) return ENV_STATUS.SOURCE_FAILED;
  if (stage === SOURCE_NEEDS_REPAIR_STAGE) return ENV_STATUS.NEEDS_REVIEW;
  if (stage === AWAITING_APPROVAL_STAGE) return ENV_STATUS.AWAITING_APPROVAL;
  if (stage === HARNESS_STAGE.WAITING_FOR_CAPACITY)
    return ENV_STATUS.WAITING_FOR_CAPACITY;
  if (stage === AWAITING_USER_INPUT_STAGE) return ENV_STATUS.NEEDS_INPUT;
  if (stage === HARNESS_STAGE.COMPLETED) return ENV_STATUS.READY;
  if (stage === HARNESS_STAGE.FAILED) return ENV_STATUS.FAILED;
  if (stage === HARNESS_STAGE.CANCELED) return ENV_STATUS.CANCELLED;
  if (stage === HARNESS_STAGE.CANCELLING) return ENV_STATUS.CANCELLING;
  if (FINALIZING_STAGES.has(stage)) return ENV_STATUS.FINALIZING;
  if (stage === HARNESS_STAGE.RUNNING) return ENV_STATUS.RUNNING;
  return ENV_STATUS.BUILDING;
};

// The list endpoint still reports a built environment as "completed"; it reads
// as Ready here for the same reason stageToStatus says so.
const LIST_STATUS_COMPLETED = "completed";

const TERMINAL_STATUSES = new Set([
  LIST_STATUS_COMPLETED,
  ENV_STATUS.READY,
  ENV_STATUS.FAILED,
  ENV_STATUS.CANCELLED,
]);

const TERMINAL_OR_RUNNING_STATUSES = new Set([
  ...TERMINAL_STATUSES,
  ENV_STATUS.RUNNING,
]);

export const envStatusFor = (stage, status) => {
  if (stage === HARNESS_STAGE.CANCELLING && !TERMINAL_STATUSES.has(status)) {
    return ENV_STATUS.CANCELLING;
  }
  if (
    SOURCE_LED_STAGES.has(stage) &&
    !TERMINAL_OR_RUNNING_STATUSES.has(status)
  ) {
    return stageToStatus(stage);
  }
  if (SOURCE_ENV_STATUSES.has(status)) return status;
  // Nothing is built until the design is approved, whatever the job is doing meanwhile.
  if (status === ENV_STATUS.AWAITING_APPROVAL) return status;
  if (status === ENV_STATUS.NEEDS_INPUT) return status;
  if (status === ENV_STATUS.READING) return status;
  if (STAGE_LED_STAGES.has(stage)) return stageToStatus(stage);
  // A design that hasn't started building is still building to the rest of the list.
  if (Object.values(DESIGN_STATE).includes(status)) return ENV_STATUS.BUILDING;
  return status === LIST_STATUS_COMPLETED ? ENV_STATUS.READY : status;
};

const readsDesign = (job) =>
  job?.metadata?.design_review?.status === DESIGN_READING;

const sourceReviewStatusFor = (
  sourceReview,
  { approvedDesign = false } = {},
) => {
  if (!sourceReview?.state) return null;
  if (sourceReview.state === "reading") {
    return sourceReview.applying
      ? ENV_STATUS.APPLYING_SOURCES
      : ENV_STATUS.READING_SOURCES;
  }
  if (sourceReview.state === "accepting") return ENV_STATUS.ADDING_SOURCES;
  if (sourceReview.state === "needs_repair") {
    return sourceReview.failed
      ? ENV_STATUS.SOURCE_FAILED
      : ENV_STATUS.NEEDS_REVIEW;
  }
  if (sourceReview.state === "ready") {
    return approvedDesign && !sourceReview.acceptance_error
      ? ENV_STATUS.ADDING_SOURCES
      : ENV_STATUS.AWAITING_APPROVAL;
  }
  return null;
};

export const jobStatusFor = (status, job) => {
  if (status?.cancel_requested_at && !terminalStages.has(status?.stage))
    return ENV_STATUS.CANCELLING;
  const byStage = stageToStatus(status?.stage);
  if (
    byStage === ENV_STATUS.READING_SOURCES ||
    byStage === ENV_STATUS.APPLYING_SOURCES ||
    byStage === ENV_STATUS.SOURCE_FAILED ||
    byStage === ENV_STATUS.NEEDS_REVIEW
  ) {
    return byStage;
  }
  if (byStage === ENV_STATUS.BUILDING && readsDesign(job)) {
    return ENV_STATUS.READING;
  }
  const sourceStage =
    status?.stage === AWAITING_APPROVAL_STAGE ||
    SOURCE_REVIEW_STAGES.includes(status?.stage);
  if (sourceStage && !readsDesign(job)) {
    const bySource = sourceReviewStatusFor(job?.metadata?.source_review, {
      approvedDesign: job?.metadata?.design_review?.status === "approved",
    });
    if (bySource) return bySource;
  }
  return byStage;
};

// The environment's build lifecycle from a job stage. Three-way, unlike the old
// inline `stage === "completed" ? "ready" : "building"` which mislabelled a
// terminal-failed job as still building (the header stuck on "Building" with the
// animation never stopping). A failed/canceled stage is now BUILD_STATUS.FAILED.
export const buildStatusFor = (stage) => {
  if (stage === HARNESS_STAGE.COMPLETED) return BUILD_STATUS.READY;
  if (stage === AWAITING_USER_INPUT_STAGE || stage === ENV_STATUS.NEEDS_INPUT)
    return BUILD_STATUS.NEEDS_INPUT;
  if (stage === HARNESS_STAGE.FAILED || stage === HARNESS_STAGE.CANCELED)
    return BUILD_STATUS.FAILED;
  return BUILD_STATUS.BUILDING;
};

// A voice transport in the detected connectors wins; any other detected
// connector is a chat agent. With NOTHING detected we can't tell — return null
// so the table shows "Not identified" rather than misreporting the env as Chat.
const agentTypeFor = (connectors = []) => {
  if (!connectors?.length) return null;
  return connectors.some((name) => VOICE_CONNECTORS.includes(name))
    ? AGENT_TYPES.VOICE
    : AGENT_TYPES.CHAT;
};

export const STALE_IN_PROGRESS_MS = 24 * 60 * 60 * 1000;

const IN_PROGRESS_BUILD_STATUSES = new Set([
  ENV_STATUS.BUILDING,
  ENV_STATUS.FINALIZING,
]);

// Runtime build stages whose transitions always refresh `content_updated_at`
// (gateway `_mark_stage` and ingestion `stage_changed`). Queued, design-reading,
// and source-review paths do not refresh it and are excluded so retried or
// requeued jobs are not surfaced as failed.
const STALE_ELIGIBLE_BUILD_STAGES = new Set([
  "acquiring_source",
  "understanding_agent",
  "capturing_site",
  "classifying_site",
  "compiling_replay",
  "generating_environment",
  "building_environment",
  "generating_data",
  "generating_scenarios",
  "validating_environment",
  "validating_scenarios",
  "connecting_agent",
  "grading",
  "uploading_artifacts",
  HARNESS_STAGE.FINALIZING,
  HARNESS_STAGE.CLEANING_UP,
]);

export function isStaleInProgress(
  status,
  updatedAt,
  nowMs = Date.now(),
  stage = null,
) {
  if (!IN_PROGRESS_BUILD_STATUSES.has(status) || !updatedAt) return false;
  if (!stage || !STALE_ELIGIBLE_BUILD_STAGES.has(stage)) return false;
  const updatedMs = Date.parse(updatedAt);
  if (!Number.isFinite(updatedMs)) return false;
  return nowMs - updatedMs > STALE_IN_PROGRESS_MS;
}

// Map one harness-jobs list item ({ job, status, credentials }) to the flat row
// the My Environments table reads. The list payload carries no description,
// tools, scenarios, sub-goals, run count or build progress, so those are left
// as placeholders until the real environments endpoint lands.
export function harnessJobToRow(item) {
  return {
    id: item?.job?.job_id,
    name: environmentName(item?.job),
    status: jobStatusFor(item?.status, item?.job),
    agentType: agentTypeFor(item?.credentials?.detected_connectors),
    updatedAt: item?.status?.updated_at ?? null,
    description: null,
    tools: null,
    scenarios: null,
    subgoals: null,
    runsTotal: 0,
    buildProgress: null,
  };
}

// The environments list reports agent type as the two live modalities; the
// table's icon column speaks AGENT_TYPES.
const ENV_AGENT_TYPE = {
  voice: AGENT_TYPES.VOICE,
  chat: AGENT_TYPES.CHAT,
  browser: "browser",
  computer: "computer",
};

// The value the API sent for `key`, null included, or NOT_PROVIDED when the
// key isn't in the payload at all.
const sent = (obj, key) =>
  obj && Object.hasOwn(obj, key) ? obj[key] : NOT_PROVIDED;

// The last run's pass rate as its run page and the Runs list read it
// (`graded_pass_rate`), not the receipt-based `pass_rate`, along with its
// lifecycle status (`status`, `runState`) and the newest completed run's rate
// so a stopping/cancelled/running run never wipes completed history to a dash.
const lastRunOf = (run, lastCompletedRun = null) => {
  if (!run) return null;
  const runState =
    runStateFor(run.status, run.stop, null, run.status_reason) ?? null;
  const lastCompleted =
    lastCompletedRun && lastCompletedRun.graded_pass_rate != null
      ? {
          rate: lastCompletedRun.graded_pass_rate,
          ordinal: lastCompletedRun.run_number ?? null,
        }
      : null;
  return {
    rate: run.graded_pass_rate ?? null,
    ordinal: run.run_number ?? null,
    status: run.status ?? null,
    runState,
    lastCompleted,
  };
};

const versionLabelOf = (version) =>
  version?.version_number != null ? `v${version.version_number}` : null;

// Map one harness-environments list row to the flat row the My Environments
// table reads. Unlike the harness-jobs projection, this payload carries the
// real description and the tool / scenario counts, and its `status` is already
// the four-state pill value.
export function harnessEnvToRow(item) {
  const adapting = item?.source_kind === "adaptation_run";
  const designing = item?.status === DESIGN_STATE.DESIGNING;
  const rawStatus =
    adapting &&
    item?.stage !== HARNESS_STAGE.CANCELED &&
    item?.stage !== HARNESS_STAGE.CANCELLING
      ? item?.status
      : envStatusFor(item?.stage, item?.status);
  const updatedAt = item?.last_updated ?? item?.created_at ?? null;
  const staleBuild =
    !adapting &&
    !designing &&
    isStaleInProgress(rawStatus, updatedAt, Date.now(), item?.stage);
  const status = staleBuild ? ENV_STATUS.FAILED : rawStatus;
  return {
    id: item?.id,
    name: item?.name,
    // A design (environment-releases.md §7.9) is followed on its job page, not the workspace.
    design: item?.source_kind === "design",
    adapting,
    // §1 always reports status and agent_type, so these are passed through
    // rather than defaulted — inventing "building"/"chat" for a missing value
    // would hide a real data gap. `agent_type` is voice, chat or browser.
    status,
    staleBuild,
    // Waiting on the person to approve its sources or design; never true while
    // sources are still reading, failed, or being accepted.
    awaitingApproval: !adapting && status === ENV_STATUS.AWAITING_APPROVAL,
    designing,
    agentType: ENV_AGENT_TYPE[item?.agent_type],
    updatedAt,
    description: item?.description ?? null,
    domain: item?.domain ?? null,
    tools: item?.tools_count ?? null,
    scenarios: item?.scenario_count ?? null,
    // buildProgress feeds the status pill's inline "n/m steps"; the list
    // carries no live progress, so it stays absent.
    subgoals: item?.sub_goals_count ?? null,
    runsTotal: item?.runs_count ?? null,
    buildProgress: null,
    agent: sent(item, "agent"),
    envVersion: versionLabelOf(item?.environment_version),
    // An older backend doesn't send last_run at all; null means never run.
    lastRun:
      sent(item, "last_run") === NOT_PROVIDED
        ? NOT_PROVIDED
        : lastRunOf(item.last_run, item.last_completed_run),
    benchmarkRelease: benchmarkReleaseFromApi(item?.benchmark_release),
    upstreamUpdate: upstreamUpdateFromApi(item?.upstream_update),
  };
}
