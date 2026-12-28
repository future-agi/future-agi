import {
  DESIGN_STEPS,
  canceledProgress,
  designProgress,
  stages,
} from "src/pages/dashboard/harness/harnessShared";
import {
  creditsFromCents,
  formatRunCreditsWithUnit,
} from "src/api/simulate-environments/runCost";
import { CAPTURE_FAILURE_COPY } from "../buildEnvironment/buildPipeline.constants";
import { AWAITING_USER_INPUT_STAGE } from "../myEnvironments.constants";
import { FAILURE_ATTRIBUTION_COPY, HELD_END_COPY } from "./workspace.constants";
import { isConnectOnly, worldTableCount } from "./world/world.constants";

export const BUILD_STEP_TOTAL = 12;

const AGENT_PHASE = {
  id: "agent",
  label: "Reading the agent",
  short: "the start",
};

const BUILD_PHASES = [
  { id: "world", label: "Writing the world", short: "the world" },
  {
    id: "scenarios",
    label: "Writing and checking scenarios",
    short: "the scenarios",
  },
  { id: "checks", label: "Running the release checks", short: "the checks" },
];

const buildPhases = (readsAgent) =>
  readsAgent ? [AGENT_PHASE, ...BUILD_PHASES] : BUILD_PHASES;

const BUILD_STEPS = [
  {
    no: 1,
    phase: "agent",
    stage: "understanding_agent",
    label: "Understanding agent",
  },
  {
    no: 2,
    phase: "world",
    stage: "generating_environment",
    label: "Generating environment",
  },
  {
    no: 3,
    phase: "world",
    stage: "building_environment",
    label: "Building environment",
  },
  { no: 4, phase: "world", stage: "generating_data", label: "Generating data" },
  {
    no: 5,
    phase: "scenarios",
    stage: "generating_scenarios",
    label: "Generating scenarios",
  },
  {
    no: 6,
    phase: "scenarios",
    stage: "validating_environment",
    label: "Validating environment",
  },
  {
    no: 7,
    phase: "scenarios",
    stage: "validating_scenarios",
    label: "Validating scenarios",
  },
  {
    no: 8,
    phase: "checks",
    stage: "connecting_agent",
    label: "Connecting agent",
  },
  { no: 9, phase: "checks", stage: "running", label: "Running" },
  { no: 10, phase: "checks", stage: "grading", label: "Grading" },
  {
    no: 11,
    phase: "checks",
    stage: "uploading_artifacts",
    label: "Uploading artifacts",
  },
  { no: 12, phase: "checks", stage: "cleaning_up", label: "Cleaning up" },
];

export const HELD_FOR_CHECK_STAGE = "waiting_for_agent_check";

// A design build (Build from scratch) reports no job stages: its steps are the design's own,
// reached as the builder's tools succeed.
const SEAL_PHASE = {
  id: "seal",
  label: "Sealing your environment",
  short: "the seal",
};
const DESIGN_PHASES = [...BUILD_PHASES.slice(0, 2), SEAL_PHASE];
const DESIGN_PHASE_OF = {
  approved: "world",
  world: "world",
  suite: "scenarios",
  sealed: "seal",
};
const DESIGN_BUILD_STEPS = DESIGN_STEPS.map((one, index) => ({
  no: index + 1,
  phase: DESIGN_PHASE_OF[one.key],
  label: one.activeLabel,
  design: true,
}));

// A copy edits the world it starts from, so its first edit also marks the design approved.
const EDITS = ["change_tool", "change_data", "change_policy_rule"];
// Scenario work runs only on a saved world. A continued design starts here, so these
// mark the world built even when it was saved in the earlier job.
const ON_A_WORLD = [
  "scenario_status",
  "submit_scenario",
  "save_scenarios",
  "prove_scenarios",
  "edit_scenario",
  "check_design",
];
const ran = (event, tools) =>
  event?.kind === "tool_result" &&
  tools.some(
    (one) =>
      event.payload?.tool === one ||
      String(event.payload?.tool || "").endsWith(`__${one}`),
  );
const used = (event, tools) => ran(event, tools) && !event.payload?.is_error;

// A later step implies the ones before it, even when its own tool failed or went unlogged.
// A continued design was approved in the job it continues.
const designReached = (conversation, resumed) => {
  const reached = designProgress(conversation);
  if (resumed || conversation?.events?.some((event) => used(event, EDITS)))
    reached.add("approved");
  if (conversation?.events?.some((event) => ran(event, ON_A_WORLD)))
    reached.add("world");
  const last = DESIGN_STEPS.findLastIndex((one) => reached.has(one.key));
  return DESIGN_STEPS.slice(0, last + 1).map((one) => one.key);
};

export function designBuildStep(conversation, { resumed = false } = {}) {
  const at = designReached(conversation, resumed).length;
  return DESIGN_BUILD_STEPS[Math.min(at, DESIGN_BUILD_STEPS.length - 1)];
}

// Its clock starts at the first build tool to succeed, once the person approved the design,
// not when the design chat opened.
export function designStartTime(conversation) {
  const approving = [...DESIGN_STEPS[0].tools, ...EDITS];
  const first = (conversation?.events || []).find((event) =>
    used(event, approving),
  );
  return first?.emitted_at || null;
}

const stepsOf = (step) => (step?.design ? DESIGN_BUILD_STEPS : BUILD_STEPS);

export const stepTotal = (step) => stepsOf(step).length;

const BEFORE_FIRST_STEP = new Set([
  "queued",
  "waiting_for_capacity",
  "admitted",
  "received",
  HELD_FOR_CHECK_STAGE,
  "acquiring_source",
  "awaiting_source_review",
  "source_review_dispatch_pending",
]);

const STAGE_ALIAS = {
  finalizing: "uploading_artifacts",
  capturing_site: "understanding_agent",
  classifying_site: "understanding_agent",
  compiling_replay: "generating_environment",
};

const CAPTURE_STAGE_LABELS = {
  capturing_site: "Capturing website",
  classifying_site: "Classifying capture",
  compiling_replay: "Compiling offline replay",
};

export function stepOfStage(stage, { readsAgent = true } = {}) {
  const named = STAGE_ALIAS[stage] || stage;
  const base = BEFORE_FIRST_STEP.has(named)
    ? BUILD_STEPS[0]
    : BUILD_STEPS.find((one) => one.stage === named) || null;
  const step = base && !readsAgent && base.no < 2 ? BUILD_STEPS[1] : base;
  if (!step) return null;
  const captureLabel = CAPTURE_STAGE_LABELS[stage];
  return captureLabel ? { ...step, stage, label: captureLabel } : step;
}

export const phaseOfStep = (step) =>
  [AGENT_PHASE, ...BUILD_PHASES, SEAL_PHASE].find(
    (phase) => phase.id === step?.phase,
  ) || null;

const stepNo = (no) => BUILD_STEPS.find((step) => step.no === no);

function producedStep(outputs) {
  const kinds = new Set((outputs || []).map((output) => output?.kind));
  if (kinds.has("scenarios")) return stepNo(8);
  if (kinds.has("environment")) return stepNo(5);
  if (kinds.has("contract")) return stepNo(2);
  return null;
}

const RESUME_STAGE_DEFAULT_STEP = {
  start: "understanding_agent",
  world: "generating_environment",
  scenarios: "generating_scenarios",
  validation: "validating_environment",
  checks: "connecting_agent",
};

export function atLeastResumePoint(step, status) {
  const resumeStep = stepOfStage(
    RESUME_STAGE_DEFAULT_STEP[status?.checkpoint?.resume_stage],
  );
  return step && resumeStep && resumeStep.no > step.no ? resumeStep : step;
}

export function endedAtHold(status, metadata) {
  if (status?.stage === "failed")
    return status.failure?.stage === HELD_FOR_CHECK_STAGE;
  return status?.stage === "canceled" && Boolean(metadata?.agent_check_hold);
}

export function stoppedStep(
  status,
  { events, outputs, designApproved, metadata } = {},
) {
  if (endedAtHold(status, metadata))
    return { ...BUILD_STEPS[0], held: status.stage };
  let step = null;
  if (status?.stage === AWAITING_USER_INPUT_STAGE) {
    const failedStage =
      status?.input_request?.failed_stage ||
      status?.checkpoint?.failed_stage ||
      RESUME_STAGE_DEFAULT_STEP[
        status?.input_request?.resume_stage ||
          status?.checkpoint?.resume_stage ||
          status?.retry_from
      ];
    step = stepOfStage(failedStage);
  } else if (status?.stage === "failed") {
    step =
      stepOfStage(status.failure?.stage) ||
      stepOfStage(status?.checkpoint?.failed_stage) ||
      stepOfStage(RESUME_STAGE_DEFAULT_STEP[status?.checkpoint?.resume_stage]);
  } else if (status?.stage === "canceled") {
    const { stoppedAt } = canceledProgress(events || []);
    step =
      (stoppedAt >= 0 ? stepOfStage(stages[stoppedAt]) : null) ||
      stepOfStage(status?.checkpoint?.failed_stage) ||
      stepOfStage(RESUME_STAGE_DEFAULT_STEP[status?.checkpoint?.resume_stage]);
  } else return null;
  step = step || producedStep(outputs) || BUILD_STEPS[0];
  return stepOfStage(step.stage, { readsAgent: !designApproved });
}

export const stoppingStep = ({ events, outputs, designApproved } = {}) =>
  stoppedStep(
    { stage: "canceled" },
    {
      events: (events || []).filter(
        (event) => event?.payload?.stage !== "cleaning_up",
      ),
      outputs,
      designApproved,
    },
  );

export const buildStartTime = (status, { events, approvedAt } = {}) => {
  if (status?.stage === "waiting_for_capacity") return null;
  if (status?.stage !== "queued" && status?.attempt_started_at)
    return status.attempt_started_at;
  // A later attempt counts only its own time, so it has none while it queues:
  // the approval or the first event would also count the wait before a retry.
  if (status?.attempt > 1) return null;
  return approvedAt || events?.[0]?.emitted_at;
};

const plural = (n, one, many = `${one}s`) =>
  `${n.toLocaleString()} ${n === 1 ? one : many}`;

const madeNote = (phaseId, counts) => {
  if (phaseId === "world")
    return [
      counts.tools ? plural(counts.tools, "tool") : null,
      counts.tables ? plural(counts.tables, "table") : null,
    ]
      .filter(Boolean)
      .join(" · ");
  if (phaseId === "scenarios")
    return counts.scenarios
      ? `${plural(counts.scenarios, "scenario")}, all three checks passed`
      : "";
  return "";
};

const rangeOf = (steps) =>
  steps.length > 1
    ? `Steps ${steps[0].no}–${steps[steps.length - 1].no}`
    : `Step ${steps[0].no}`;

const KEPT_PHASES_BY_RESUME = {
  world: new Set(["agent"]),
  scenarios: new Set(["agent", "world"]),
  validation: new Set(["agent", "world"]),
  checks: new Set(["agent", "world", "scenarios"]),
};

export function phaseRows(
  step,
  {
    stopped = false,
    pausedForInput = false,
    stopping = false,
    kept = false,
    retryFrom = null,
    readsAgent = false,
    counts = {},
  } = {},
) {
  const phases = step.design
    ? DESIGN_PHASES
    : buildPhases(readsAgent || step.phase === "agent");
  const at = phases.findIndex((phase) => phase.id === step.phase);
  const keptPhaseSet = retryFrom
    ? KEPT_PHASES_BY_RESUME[retryFrom] || null
    : null;
  return phases.map((phase, index) => {
    const steps = stepsOf(step).filter((one) => one.phase === phase.id);
    const base = { id: phase.id, label: phase.label, range: rangeOf(steps) };
    if (step.held)
      return index
        ? { ...base, state: "next", note: "Not run" }
        : { ...base, state: "stopped", note: HELD_END_COPY[step.held] };
    if (index < at) {
      const made = madeNote(phase.id, counts);
      const isPhaseKept =
        stopped &&
        (kept || Boolean(keptPhaseSet && keptPhaseSet.has(phase.id)));
      const word = isPhaseKept ? "Kept" : "Done";
      return {
        ...base,
        state: "done",
        note: made ? `${word} · ${made}` : word,
      };
    }
    if (index === at && stopping)
      return { ...base, state: "now", note: `Stopping at ${step.label}` };
    if (index === at) {
      const before = steps.filter((one) => one.no < step.no).length;
      const progress = before
        ? ` · ${before} of ${steps.length} steps done`
        : "";
      const prefix = pausedForInput
        ? "Waiting for input at"
        : stopped
          ? "Stopped at"
          : "Now:";
      return {
        ...base,
        state: stopped ? "stopped" : "now",
        note: `${prefix} ${step.label}${progress}`,
      };
    }
    return {
      ...base,
      state: "next",
      note: stopped || stopping ? "Not run" : "Not started",
    };
  });
}

export function keptLine(
  step,
  counts = {},
  { designApproved = false, retryFrom = null } = {},
) {
  if (!retryFrom || retryFrom === "start")
    return designApproved ? "Your design is kept." : "";
  if (retryFrom === "world")
    return "Your agent contract is kept; resuming starts at world generation.";
  if (retryFrom === "scenarios")
    return counts.tables
      ? `The contract and world (${plural(counts.tables, "table")}) are kept; resuming starts at scenario generation.`
      : "The contract and world are kept; resuming starts at scenario generation.";
  if (retryFrom === "validation")
    return counts.scenarios
      ? `The world and its ${plural(counts.scenarios, "scenario")} are kept; resuming starts at validation.`
      : "Reading, world, and scenarios are kept; resuming starts at validation.";
  const done = (phaseId) =>
    BUILD_STEPS.filter((one) => one.phase === phaseId).every(
      (one) => one.no < step.no,
    );
  const parts = [];
  if (done("world"))
    parts.push(
      counts.tables
        ? `The world and its ${plural(counts.tables, "table")} are kept`
        : counts.tools
          ? `The world and its ${plural(counts.tools, "tool")} are kept`
          : "The world is kept",
    );
  else if (designApproved) parts.push("Your design is kept");
  if (done("scenarios") && counts.scenarios)
    parts.push(`its ${plural(counts.scenarios, "scenario")} too`);
  return parts.length ? `${parts.join(", and ")}.` : "";
}

// The build's consumption.ai_credits, which the API counts in cents.
export const spentLine = (aiCredits) =>
  typeof aiCredits === "number" && aiCredits > 0
    ? `Spent ${formatRunCreditsWithUnit(creditsFromCents(aiCredits))} before it stopped.`
    : "";

const TAB_WRITTEN_BY = {
  contract: "agent",
  world: "world",
  actors: "scenarios",
  scenarios: "scenarios",
  evals: "scenarios",
  versions: "checks",
};

// A design writes its contract with the world and saves its version when it seals.
const DESIGN_TAB_WRITTEN_BY = {
  ...TAB_WRITTEN_BY,
  contract: "world",
  versions: "seal",
};

const OPENS_WHEN_LANDED = new Set(["versions"]);

const WORLD_SEALED_STEP = 6;

export const landedOf = (env, step, { versions = false } = {}) => ({
  contract: Boolean(env?.contractReady),
  world:
    isConnectOnly(env) ||
    worldTableCount(env) > 0 ||
    (step?.design
      ? DESIGN_BUILD_STEPS.filter((one) => one.phase === "world").every(
          (one) => one.no < step.no,
        )
      : (step?.no || 0) > WORLD_SEALED_STEP),
  versions: Boolean(versions),
});

/**
 * @param {import("./shell/workspaceShell.types").BuildStep | null | undefined} step
 * @param {{ stopped?: boolean, reason?: string | null, landed?: Partial<ReturnType<typeof landedOf>> }} [options]
 * @returns {import("./shell/workspaceShell.types").TabWaits}
 */
export function tabWaits(
  step,
  { stopped = false, reason = null, landed = {} } = {},
) {
  if (!step) return {};
  const waits = {};
  const writtenBy = step.design ? DESIGN_TAB_WRITTEN_BY : TAB_WRITTEN_BY;
  Object.entries(writtenBy).forEach(([tab, phaseId]) => {
    const steps = stepsOf(step).filter((one) => one.phase === phaseId);
    const written = steps.every((one) => one.no < step.no);
    if (OPENS_WHEN_LANDED.has(tab) && landed[tab] !== false) return;
    if (written && landed[tab] !== false) return;
    const phase = phaseOfStep(written ? step : steps[0]);
    waits[tab] = {
      phase: phase.label,
      now: !stopped && (written || step.phase === phaseId),
      stopped,
      step: step.label,
      held: Boolean(step.held),
      reason: stopped ? reason : null,
    };
  });
  return waits;
}

export function stopCase(status, step) {
  if (status?.stage === AWAITING_USER_INPUT_STAGE) {
    return "needsInput";
  }
  if (status?.stage === "canceled") return "canceled";
  const publicAttribution = status?.public_failure?.attribution;
  if (publicAttribution) return publicAttribution;
  const summaryOwner = status?.failure_summary?.owner;
  const summaryCode = status?.failure_summary?.code;
  if (summaryOwner === "agent_code") return "agentCode";
  if (
    summaryOwner === "agent_config" ||
    summaryCode === "node_native_addon_unsupported"
  ) {
    return "agentConfig";
  }
  const failure = status?.failure || {};
  if (failure.domain === "infrastructure") return "ours";
  if (step?.phase === "agent") return "agent";
  if (step?.phase === "checks")
    return step.stage === "connecting_agent" || failure.domain === "agent"
      ? "checks"
      : "checksOther";
  if (step?.phase === "scenarios") return "scenarios";
  return "world";
}

const REJECTED_TOOL = /certification rejected:\s*([A-Za-z0-9_.-]+)/;
const EGRESS_BLOCKED_CODE = "egress_blocked";
const EGRESS_SETTING =
  "Additional egress domains (security.allowed_egress_domains)";
const EGRESS_HOST_RE =
  /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{1,58}[a-z0-9])$/;

const rejectedTool = (failure) =>
  REJECTED_TOOL.exec(failure?.message || "")?.[1] || null;

function blockedHostsOf(failure) {
  const raw = failure?.details?.blocked_hosts;
  if (!Array.isArray(raw)) return [];
  const hosts = new Set();
  for (const item of raw) {
    if (typeof item !== "string") continue;
    const host = item.trim().toLowerCase().replace(/\.+$/, "");
    if (
      host.length > 253 ||
      host.endsWith(".localhost") ||
      !EGRESS_HOST_RE.test(host)
    )
      continue;
    hosts.add(host);
    if (hosts.size >= 10) break;
  }
  return [...hosts];
}

function egressBlockedSentence(failure) {
  const hosts = blockedHostsOf(failure);
  const target = hosts.join(", ") || "a website";
  const sites = hosts.length > 1 ? "these websites" : "this website";
  return (
    `The environment blocked the request to ${target}. ` +
    "Only approved websites are allowed. " +
    `To allow access, add ${sites} to ${EGRESS_SETTING}.`
  );
}

export function stopSentence(status, step) {
  if (status?.stage === "canceled") {
    return FAILURE_ATTRIBUTION_COPY.fallbacks.canceled;
  }
  const publicFailure = status?.public_failure;
  if (publicFailure) {
    return (
      publicFailure.message ||
      publicFailure.title ||
      FAILURE_ATTRIBUTION_COPY.fallbacks[publicFailure.attribution] ||
      FAILURE_ATTRIBUTION_COPY.fallbacks.platform_internal
    );
  }
  const kind = stopCase(status, step);
  const words = FAILURE_ATTRIBUTION_COPY.sentence;
  if (kind === "needsInput") {
    return status?.input_request?.summary || words.needsInput;
  }
  if (kind === "agentCode") {
    return (
      status?.failure_summary?.message ||
      status?.failure_summary?.title ||
      words.agentCode
    );
  }
  if (kind === "agentConfig") {
    return (
      status?.failure_summary?.message ||
      status?.failure_summary?.title ||
      words.agentConfig
    );
  }
  const failure = status?.failure;
  if (failure?.code && CAPTURE_FAILURE_COPY[failure.code]) {
    return CAPTURE_FAILURE_COPY[failure.code].detail;
  }
  if (
    failure?.code === EGRESS_BLOCKED_CODE ||
    failure?.cause === EGRESS_BLOCKED_CODE
  ) {
    return failure.person_message || egressBlockedSentence(failure);
  }
  if (
    failure?.stage === "understanding_agent" &&
    failure.person_message &&
    [
      "reading_job_invalid",
      "job_validation_failed",
      "livekit_agent_name_missing",
      "livekit_phone_number_invalid",
      "agent_prompt_missing",
      "agent_prompt_too_long",
      "phone_number_invalid",
      "phone_dialer_config_invalid",
    ].includes(failure.code)
  ) {
    return failure.person_message;
  }
  if (kind === "checks") return status?.failure?.person_message || words.checks;
  if (kind === "agent") return status?.failure?.person_message || words.agent;
  if (
    (kind === "world" || kind === "scenarios") &&
    step?.stage === "validating_environment"
  ) {
    const tool = rejectedTool(status?.failure);
    if (tool) return words.toolUntruthful(tool);
    if (status?.failure?.person_message) return status.failure.person_message;
    if (status?.failure?.cause === "tool_not_bound") return words.toolNotBound;
    return words.worldCheck;
  }
  return (
    words[kind] ||
    FAILURE_ATTRIBUTION_COPY.fallbacks[kind] ||
    FAILURE_ATTRIBUTION_COPY.fallbacks.platform_internal
  );
}
