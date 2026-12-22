// The full build pipeline as data, grouped by milestone. The header's coarse
// milestones (Agent, Contract, Environment, Scenarios) sit on top of twelve
// steps: seven in the "setup" phase (building the environment) and five in the
// "run" phase (the first run). Each step's live status is derived from the
// `done` milestone set the builder publishes, so the popover and the header
// cannot drift. Ported verbatim from the designer's _mock/buildPipeline.js.

import {
  stages,
  stageState,
  STAGE_STATE,
  terminalStages,
  readable,
} from "src/pages/dashboard/harness/harnessShared";


export const PIPELINE_PHASE = { SETUP: "setup", RUN: "run" };

export const MILESTONE = {
  UNDERSTAND: "understand",
  BUILD: "build",
  SCENARIOS: "scenarios",
  AGENT: "agent",
};

export const STEP_STATUS = {
  DONE: "done",
  RUNNING: "running",
  PENDING: "pending",
  FAILED: "failed",
};

export const BUILD_PIPELINE = [
  {
    id: "understand",
    phase: "setup",
    milestone: "understand",
    label: "Understanding agent",
    detail: "Reading tools, prompts, guardrails and data from the source",
  },
  {
    id: "generate-env",
    phase: "setup",
    milestone: "build",
    label: "Generating environment",
    detail: "Deriving the world the tools act on",
  },
  {
    id: "build-env",
    phase: "setup",
    milestone: "build",
    label: "Building environment",
    detail: "Writing handlers so every tool call hits real state",
  },
  {
    id: "validate-env",
    phase: "setup",
    milestone: "build",
    label: "Validating environment",
    detail: "Every tool answered truthfully, including a truthful refusal",
  },
  {
    id: "generate-data",
    phase: "setup",
    milestone: "build",
    label: "Generating data",
    detail: "Seeding the awkward rows the use cases actually need",
  },
  {
    id: "generate-scenarios",
    phase: "setup",
    milestone: "scenarios",
    label: "Generating scenarios",
    detail: "Drafting one scenario per real use case, with sub-goals",
  },
  {
    id: "validate-scenarios",
    phase: "setup",
    milestone: "scenarios",
    label: "Validating scenarios",
    detail: "Three gates: ready, solvable, not vacuous. Kept only if all three pass",
  },
  {
    id: "connect-agent",
    phase: "run",
    milestone: "agent",
    label: "Connecting agent",
    detail: "Wiring the shadow agent to the sandbox for the first run",
  },
  {
    id: "run",
    phase: "run",
    milestone: "agent",
    label: "Running",
    detail: "Playing the scenarios against the agent, one episode at a time",
  },
  {
    id: "grade",
    phase: "run",
    milestone: "agent",
    label: "Grading",
    detail: "Settling every check from world state and tool logs",
  },
  {
    id: "upload",
    phase: "run",
    milestone: "agent",
    label: "Uploading artifacts",
    detail: "Persisting traces, transcripts, tool logs and eval results",
  },
  {
    id: "completed",
    phase: "run",
    milestone: "agent",
    label: "Completed",
    detail: "The first run is on record and the environment is ready to iterate",
  },
];

export const STAGE_ORDER = ["understand", "build", "scenarios"];

export const URL_GYM_CAPTURE_STAGES = [
  {
    id: "capturing_site",
    stage: "capturing_site",
    milestone: MILESTONE.UNDERSTAND,
    label: "Capturing website",
    detail:
      "Crawling authorized pages, interactions, and network traffic in an isolated browser",
  },
  {
    id: "classifying_site",
    stage: "classifying_site",
    milestone: MILESTONE.UNDERSTAND,
    label: "Classifying capture",
    detail:
      "Analyzing site architecture to select offline replay, hybrid, or full clone",
  },
  {
    id: "compiling_replay",
    stage: "compiling_replay",
    milestone: MILESTONE.UNDERSTAND,
    label: "Compiling offline replay",
    detail:
      "Sealing captured assets, routes, and stateful handlers into an offline environment",
  },
];

export const CAPTURE_FAILURE_COPY = {
  capture_mfa_required: {
    title: "Multi-factor authentication required",
    detail:
      "The website requested an MFA, OTP, or 2FA verification step during capture. Use a test account or sandbox tenant without interactive MFA.",
    retryable: false,
  },
  capture_bot_wall: {
    title: "Blocked by bot protection",
    detail:
      "The website returned a CAPTCHA or anti-bot challenge during capture. Retry from an authorized test environment or allowlist the capture browser.",
    retryable: true,
  },
  capture_unsupported_auth: {
    title: "Unsupported sign-in flow",
    detail:
      "The website redirected to an external SSO/OAuth provider or used an unsupported authentication challenge. Provide a test-tenant credential or session cookie bundle.",
    retryable: false,
  },
};

export const PIPELINE_PHASES = [
  { id: "setup", label: "Setup: building the environment" },
  { id: "run", label: "First run: putting the agent through it" },
];

// Compute the pipeline's live status. `done` is the builder's own set of
// milestone ids, so the mapping is direct: a milestone being complete implies
// every step under it is complete. The first pending step becomes the running
// one only while `running` is true; otherwise it stays pending so a paused
// pipeline does not look like a failed one. `failure` is optional
// ({ stepId, title, detail, retryable }); when present that step lands "failed"
// and every step after it stays pending — a failure halts the pipeline.
export const pipelineStatus = (done = [], running = false, currentPhase = "setup", failure = null) => {
  const doneSet = new Set(done);
  const failedIndex = failure?.stepId
    ? BUILD_PIPELINE.findIndex((s) => s.id === failure.stepId)
    : -1;
  let seenPending = false;
  let halted = false;

  return BUILD_PIPELINE.map((step, index) => {
    if (failure && failure.stepId === step.id) {
      halted = true;
      return { ...step, status: "failed", failure };
    }
    // Steps in the "run" phase only start once we actually kick off a run;
    // until then they stay pending regardless of milestone completion.
    const skip = step.phase === "run" && currentPhase !== "run";
    const completedBeforeFailure =
      failedIndex > 0 && index < failedIndex && step.phase === "setup";
    const complete = !skip && (doneSet.has(step.milestone) || completedBeforeFailure);
    let status = complete ? "done" : "pending";

    if (halted) return { ...step, status: "pending" };
    // A run-phase step never shows as "running" while we're still in setup, so a
    // chat message or aside chip after 7/7 can't relight the pipeline / pill.
    if (skip) return { ...step, status: "pending" };
    if (!complete && !seenPending) {
      status = running ? "running" : "pending";
      seenPending = true;
    }
    return { ...step, status };
  });
};

// Maps each backend build stage to its exact step id in BUILD_PIPELINE.
const STAGE_TO_STEP_ID = {
  acquiring_source: "understand",
  understanding_agent: "understand",
  capturing_site: "understand",
  classifying_site: "understand",
  compiling_replay: "understand",
  generating_environment: "generate-env",
  building_environment: "build-env",
  validating_environment: "validate-env",
  generating_data: "generate-data",
  generating_scenarios: "generate-scenarios",
  validating_scenarios: "validate-scenarios",
};

const BARE_ERROR_CLASS_RE = /^[A-Z][A-Za-z0-9_]*(?:Error|Exception):?\s*$/;
const TRAILING_BARE_ERROR_CLASS_RE = /\s+[A-Z][A-Za-z0-9_]*(?:Error|Exception):\s*$/;

const sanitizeFailureDetail = (raw) => {
  if (typeof raw !== "string") return "";
  const trimmed = raw.trim();
  if (!trimmed || BARE_ERROR_CLASS_RE.test(trimmed)) return "";
  return trimmed.replace(TRAILING_BARE_ERROR_CLASS_RE, "").trim();
};

export const formatBuildFailureDetail = (
  rawFailure,
  stageLabel = "",
  { retryable = true } = {},
) => {
  const candidates = [
    rawFailure?.person_message,
    rawFailure?.public_failure?.message,
    rawFailure?.message,
  ];
  for (const candidate of candidates) {
    const cleaned = sanitizeFailureDetail(candidate);
    if (cleaned) return cleaned;
  }
  const nextStep = retryable
    ? "Retry the build or review your agent configuration."
    : "Review your agent configuration.";
  const normalizedStage = String(stageLabel || "").trim();
  if (normalizedStage && normalizedStage.toLowerCase() !== "build") {
    return `Stopped during ${normalizedStage.toLowerCase()}. ${nextStep}`;
  }
  return `The build stopped before finishing. ${nextStep}`;
};

export const buildFailureHeadline = (failure, timeline = [], fallbackLabel = "") => {
  if (!failure) return "";
  if (failure.canceled) return "";
  if (!failure.stageKnown) return fallbackLabel;
  const failedStep =
    timeline.find((s) => s.status === "failed") ||
    (failure.stepId ? BUILD_PIPELINE.find((s) => s.id === failure.stepId) : null);
  if (failedStep?.label) {
    return `Build failed during ${failedStep.label.toLowerCase()}`;
  }
  return fallbackLabel;
};

// The backend stages that make up each build milestone — the same grouping as
// harnessShared's EVENT_STAGE_GROUPS.
const MILESTONE_STAGES = {
  understand: [
    "acquiring_source",
    "understanding_agent",
    "capturing_site",
    "classifying_site",
    "compiling_replay",
  ],
  build: ["generating_environment", "building_environment", "generating_data"],
  scenarios: ["generating_scenarios", "validating_environment", "validating_scenarios"],
};

// Map a real harness job (getHarnessJob) into the `{ done, running, failure }`
// slice the header + building pane read — the live replacement for the mock
// timers. `done` stays milestone-keyed (understand|build|scenarios) so
// STAGE_ORDER.every and the deriving labels keep working. Reuses the product's
// `stageState` verbatim: an early/unknown stage (queued/admitted) credits
// nothing, and a failure anchors on `status.failure.stage` exactly as the
// product stepper does.
export const jobToBuildProgress = (job) => {
  const status = job?.status;
  if (!status) return { done: [], running: false, failure: null };
  const events = job.events || [];
  const stage = status.stage;

  const done = [];
  Object.entries(MILESTONE_STAGES).forEach(([milestone, group]) => {
    const groupStates = group.map((name) =>
      stageState(status, stages.indexOf(name), events),
    );
    const complete =
      stage === "completed" ||
      (groupStates.length && groupStates.every((s) => s === STAGE_STATE.DONE));
    if (complete) done.push(milestone);
  });

  const running = !terminalStages.has(stage);

  let failure = null;
  if (stage === "canceled") {
    // A cancel is terminal but not a step failure. Mark it so the view freezes
    // the deriving animation (it keys off `failure`), with a null stepId so the
    // pipeline stops where it was rather than lighting a step red.
    failure = {
      stepId: null,
      title: "canceled",
      detail: "You stopped this build.",
      retryable: false,
      canceled: true,
    };
  } else if (stage === "failed") {
    const failStage = status.failure?.stage;
    const failCode = status.failure?.code;
    const captureCopy = failCode ? CAPTURE_FAILURE_COPY[failCode] : null;
    const directStepId = failStage ? STAGE_TO_STEP_ID[failStage] : null;
    const milestoneFromStage = failStage
      ? Object.keys(MILESTONE_STAGES).find((m) =>
          MILESTONE_STAGES[m].includes(failStage),
        )
      : null;
    const stageKnown = Boolean(directStepId || milestoneFromStage);
    const milestone =
      milestoneFromStage ||
      BUILD_PIPELINE.find((s) => !done.includes(s.milestone))?.milestone;
    const step =
      (directStepId && BUILD_PIPELINE.find((s) => s.id === directStepId)) ||
      BUILD_PIPELINE.find((s) => s.milestone === milestone);
    const stageLabel = stageKnown
      ? step?.label || readable(failStage || "build")
      : readable(failStage || "build");
    const retryable =
      typeof status.failure?.retryable === "boolean"
        ? status.failure.retryable
        : status.failure?.domain === "infrastructure";
    const failureDetailInput =
      status.failure || status.public_failure
        ? {
            ...(status.failure || {}),
            public_failure: status.public_failure || status.failure?.public_failure,
          }
        : null;
    failure = captureCopy
      ? {
          stepId: step?.id || BUILD_PIPELINE[0].id,
          stageKnown,
          code: failCode,
          title: captureCopy.title,
          detail: captureCopy.detail,
          retryable: captureCopy.retryable,
        }
      : {
          stepId: step?.id || BUILD_PIPELINE[0].id,
          stageKnown,
          title: stageLabel,
          // A named cause, or our infrastructure, reads in plain words; never
          // surface a bare exception class name without an explanation.
          detail: formatBuildFailureDetail(
            failureDetailInput,
            stageKnown ? stageLabel : "",
            { retryable },
          ),
          retryable,
        };
  }

  return { done, running, failure };
};

export const pipelineSummary = (steps) => {
  const done = steps.filter((s) => s.status === "done").length;
  const running = steps.some((s) => s.status === "running");
  const failed = steps.find((s) => s.status === "failed") || null;

  let label;
  if (failed) {
    label = `Failed at ${failed.label.toLowerCase()}`;
  } else if (running) {
    label = `Running · ${done} of ${steps.length}`;
  } else {
    label = `${done} of ${steps.length} complete`;
  }

  return { done, total: steps.length, running, failed, label };
};
