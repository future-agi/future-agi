import {
  canceledProgress,
  stages,
} from "src/api/simulate-environments/harnessJob";

export {
  HARNESS_STAGE,
  canceledProgress,
  completedStageCount,
  environmentName,
  readable,
  stages,
  terminalStages,
} from "src/api/simulate-environments/harnessJob";

// Four visual states for the run checklist.
export const STAGE_STATE = {
  DONE: "done",
  ACTIVE: "active",
  FAILED: "failed",
  STOPPED: "stopped",
  PENDING: "pending",
};

// `status.stage` holds the terminal outcome once a run ends, and "failed"/"canceled" are not
// members of `stages` — so indexing on it strands every row at -1 and blanks the checklist.
// A failed run instead names the stage it failed in via `failure.stage`, which is in the same
// vocabulary as `stages`, so that is what anchors the completed/errored split.
//
// When there is nothing to anchor on (a cancel, or a failure stage outside the list) every row
// stays pending: marking stages complete without evidence would invent progress that may not
// have happened.
export const stageState = (status, index, events = []) => {
  const stage = status?.stage;
  if (stage === "completed") return STAGE_STATE.DONE;

  if (stage === "failed") {
    const failedIndex = stages.indexOf(status?.failure?.stage);
    if (failedIndex < 0) return STAGE_STATE.PENDING;
    if (index < failedIndex) return STAGE_STATE.DONE;
    if (index === failedIndex) return STAGE_STATE.FAILED;
    return STAGE_STATE.PENDING;
  }

  if (stage === "canceled") {
    const { doneStages, stoppedAt } = canceledProgress(events);
    if (index === stoppedAt) return STAGE_STATE.STOPPED;
    if (doneStages.has(stages[index])) return STAGE_STATE.DONE;
    return STAGE_STATE.PENDING;
  }

  const currentIndex = stages.indexOf(stage);
  if (currentIndex < 0) return STAGE_STATE.PENDING;
  if (index < currentIndex) return STAGE_STATE.DONE;
  // The stage the runner is in is in progress, not finished. Ticking it green here is what
  // made a running job read as though it had already completed the step.
  if (index === currentIndex) return STAGE_STATE.ACTIVE;
  return STAGE_STATE.PENDING;
};

export const displayText = (value, fallback = "") => {
  if (value === null || value === undefined) return fallback;
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") {
    return String(value);
  }
  try {
    return JSON.stringify(value);
  } catch {
    return fallback;
  }
};

// "sha256:<64 hex>" reads as noise in a label; the first 12 hex digits identify it on screen.
export const shortDigest = (digest) => {
  const text = String(digest || "");
  const hex = text.startsWith("sha256:") ? text.slice(7) : text;
  return hex ? hex.slice(0, 12) : "";
};

// How agent-learning-kit's adaptation workbench opens its approval question (`approval_question`).
export const isAdaptationApproval = (question) =>
  String(question?.prompt || "").startsWith("Use this binding for ");

// A design's steps (environment-releases.md §7.9), each done once the builder's tool for it
// succeeded. Building starts only after the person approves the proposal, so the first build
// tool to succeed marks the design approved.
export const DESIGN_STEPS = [
  {
    key: "approved",
    label: "Design approved",
    activeLabel: "Preparing your design",
    tools: [
      "create_schema",
      "define_tool",
      "add_policy_rule",
      "import_rows",
      "save_world",
    ],
  },
  {
    key: "world",
    label: "World, tools and rules built",
    activeLabel: "Building the world, tools and rules",
    tools: ["save_world"],
  },
  {
    key: "suite",
    label: "Scenarios written and proved",
    activeLabel: "Writing and proving scenarios",
    tools: ["check_design"],
  },
  {
    key: "sealed",
    label: "Sealed as your environment",
    activeLabel: "Sealing your environment",
    tools: ["finish_design"],
  },
];

// The failure codes of a design that can be continued from its checkpoint.
export const CONTINUABLE_DESIGN_CODES = ["design_waiting", "design_unfinished"];

export const designProgress = (conversation) => {
  const done = new Set();
  for (const event of conversation?.events || []) {
    if (event?.kind !== "tool_result" || event?.payload?.is_error) continue;
    const tool = String(event?.payload?.tool || "");
    for (const step of DESIGN_STEPS) {
      if (step.tools.some((one) => tool === one || tool.endsWith(`__${one}`))) {
        done.add(step.key);
      }
    }
  }
  return done;
};

// The answers that workbench takes as yes; any other keeps the binding open.
const ADAPTATION_YES = new Set([
  "yes",
  "y",
  "true",
  "approve",
  "approved",
  "ok",
]);
export const isAdaptationYes = (answer) =>
  ADAPTATION_YES.has(
    String(answer || "")
      .trim()
      .toLowerCase(),
  );

export const BINDING_MODE_LABELS = {
  canonical: "Canonical",
  tool_routed: "Tool-routed",
  conversation_only: "Conversation only",
};

export const SCENARIO_ORIGIN_LABELS = {
  base: "Base",
  specialized: "Specialized",
  custom: "Custom",
};

export const percent = (rate) =>
  typeof rate === "number" && Number.isFinite(rate)
    ? `${Math.round(rate * 100)}%`
    : "\u2014";
// credentials.detected_connectors is how ALK reports what the submitted source talks to.
// It is lexical detection over the source files, so it is multi-valued and a voice agent
// that also serves HTTP reports both — check for a voice transport before falling back to chat.
const VOICE_CONNECTORS = ["livekit", "vapi", "retell", "twilio", "pipecat"];

export const agentTypeIcon = (item) => {
  const connectors = item?.credentials?.detected_connectors || [];
  if (connectors.some((name) => VOICE_CONNECTORS.includes(name))) {
    return { src: "/assets/icons/ic_voice.svg", label: "Voice agent" };
  }
  if (connectors.includes("http")) {
    return { src: "/assets/icons/ic_chat_single.svg", label: "Chat agent" };
  }
  // Nothing detected, or only non-transport signals such as mcp. Those say what the
  // agent uses, not how a caller reaches it, so the type genuinely is not known yet.
  return { src: "/assets/icons/ic_bot.svg", label: "Not detected" };
};

const FRIENDLY_HARNESS_ERROR_MESSAGES = {
  public_base_url_missing:
    "Hosted Simulate environments require a public HTTPS callback URL configured by your workspace administrator. Set a public HTTPS API URL in your deployment configuration to enable hosted runs and environment design.",
  public_base_url_invalid:
    "The configured Simulate callback URL must use HTTPS with a valid hostname. Ask your workspace administrator to update the deployment configuration.",
  sandbox_sdk_missing:
    "Hosted Simulate environments require the optional sandbox runtime package to be installed on this server. Ask your workspace administrator to install the sandbox extra or rebuild with sandbox support.",
  sandbox_provider_not_configured:
    "Hosted Simulate environments require a configured sandbox provider (Daytona or E2B) and runtime template. Ask your workspace administrator to configure the sandbox provider in deployment settings.",
  simulator_model_not_configured:
    "Hosted Simulate environments require a configured simulator model provider. Ask your workspace administrator to configure simulator model credentials or an AI Gateway model.",
};

const scrubRawHarnessEnvText = (text) => {
  if (typeof text !== "string") return text;
  if (text.includes("HARNESS_PUBLIC_BASE_URL")) {
    return text.toLowerCase().includes("https")
      ? FRIENDLY_HARNESS_ERROR_MESSAGES.public_base_url_invalid
      : FRIENDLY_HARNESS_ERROR_MESSAGES.public_base_url_missing;
  }
  if (
    text.includes("DAYTONA_API_KEY") ||
    text.includes("ALK_DAYTONA_") ||
    text.includes("E2B_API_KEY") ||
    text.includes("ALK_E2B_") ||
    text.includes("HOSTED_SANDBOX_PROVIDER")
  ) {
    return FRIENDLY_HARNESS_ERROR_MESSAGES.sandbox_provider_not_configured;
  }
  if (text.includes("EXTRAS=sandbox") || text.includes("Dockerfile.oss")) {
    return FRIENDLY_HARNESS_ERROR_MESSAGES.sandbox_sdk_missing;
  }
  return text;
};

export const errorMessage = (error, fallback = "Something went wrong") => {
  if (typeof error === "string" && error.trim()) {
    return scrubRawHarnessEnvText(error);
  }
  // Axios keeps the actionable API payload under response.data. Contract
  // validation errors instead expose their explanation directly on the Error.
  const payload = error?.response?.data || error;
  if (
    typeof payload?.error === "string" &&
    FRIENDLY_HARNESS_ERROR_MESSAGES[payload.error]
  ) {
    return FRIENDLY_HARNESS_ERROR_MESSAGES[payload.error];
  }
  const detail = payload?.detail;
  if (typeof detail === "string" && detail.trim()) {
    return scrubRawHarnessEnvText(detail);
  }
  // DRF field errors arrive as {field: ["message"]} rather than a string.
  if (detail && typeof detail === "object") {
    const first = Object.values(detail).flat().find(Boolean);
    if (typeof first === "string") return scrubRawHarnessEnvText(first);
  }
  // A harness error body carries a code in `error` and the sentence in `message`.
  if (typeof payload?.message === "string" && payload.message.trim()) {
    return scrubRawHarnessEnvText(payload.message);
  }
  if (typeof payload?.error === "string" && payload.error.trim())
    return scrubRawHarnessEnvText(payload.error);
  if (typeof error?.message === "string" && error.message.trim())
    return scrubRawHarnessEnvText(error.message);
  return fallback;
};
