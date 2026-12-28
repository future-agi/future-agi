// Helpers for grouping consecutive build activity steps between assistant
// messages into collapsible step groups.

export const ACTIVITY_STEP_KINDS = new Set(["tool", "file", "json", "group"]);

const BACKGROUND_ACTIVITY_TITLE = "Background run activity";
const STAGE_LINE_RE = /^Moved to (.+)$/i;

export function isActivityStep(step) {
  return Boolean(step && ACTIVITY_STEP_KINDS.has(step.kind));
}

export function stepDisplayName(step) {
  if (!step) return "Step";
  return step.label || step.path || step.text || "Step";
}

function flattenActivitySteps(steps) {
  const flat = [];
  for (let i = 0; i < steps.length; i += 1) {
    const step = steps[i];
    if (step.kind === "group") {
      const lines = Array.isArray(step.lines) ? step.lines : [];
      lines.forEach((line, li) => {
        flat.push({
          id: `${step.id ?? `grp-${i}`}-line-${li}`,
          kind: "activity",
          text: line,
          state: "completed",
        });
      });
    } else {
      flat.push(step);
    }
  }
  return flat;
}

/**
 * Partition a builder turn's steps so runs of 2+ consecutive build activity
 * steps (tool calls, file writes, json snapshots, and adjacent activity groups)
 * fold into a single collapsed step-group item. Assistant messages, thoughts,
 * questions, errors, and lifecycle markers always stay outside any group.
 */
export function groupTurnSteps(steps) {
  if (!Array.isArray(steps) || steps.length === 0) return [];
  const items = [];
  let run = [];
  let runStart = 0;

  const flush = () => {
    if (run.length === 0) return;
    if (run.length === 1) {
      items.push({ type: "step", step: run[0] });
    } else {
      const flat = flattenActivitySteps(run);
      items.push({
        type: "group",
        id: `step-group-${run[0].id ?? runStart}`,
        steps: flat,
      });
    }
    run = [];
  };

  for (let i = 0; i < steps.length; i += 1) {
    const step = steps[i];
    if (isActivityStep(step)) {
      if (run.length === 0) runStart = i;
      run.push(step);
    } else {
      flush();
      items.push({ type: "step", step });
    }
  }
  flush();
  return items;
}

function isBackgroundActivityTurn(turn) {
  return (
    turn?.role === "builder" &&
    turn.title === BACKGROUND_ACTIVITY_TITLE &&
    !turn.card &&
    Array.isArray(turn.steps) &&
    turn.steps.length > 0 &&
    turn.steps.every(isActivityStep)
  );
}

function isUntitledBuilderTurn(turn) {
  return turn?.role === "builder" && !turn.title;
}

const TURN_CONTINUATION_KINDS = new Set(["error", "cancelled"]);

function isMergeableContinuationStep(step) {
  return isActivityStep(step) || Boolean(step && TURN_CONTINUATION_KINDS.has(step.kind));
}

/**
 * Merge adjacent "Background run activity" turns with neighboring untitled
 * builder turns when their boundary contains only activity steps (or a
 * terminal turn outcome like error/cancelled emitted right after a stage
 * transition), so build stage/activity events and tool calls between assistant
 * messages collapse into one step group and keep turn failure context intact.
 */
export function mergeActivityTurns(turns) {
  if (!Array.isArray(turns) || turns.length < 2) return turns || [];
  const merged = [];

  for (let i = 0; i < turns.length; i += 1) {
    const turn = turns[i];
    const prev = merged[merged.length - 1];

    if (
      prev &&
      isBackgroundActivityTurn(prev) &&
      isUntitledBuilderTurn(turn) &&
      Array.isArray(turn.steps) &&
      turn.steps.length > 0 &&
      isMergeableContinuationStep(turn.steps[0])
    ) {
      merged[merged.length - 1] = {
        ...turn,
        id: prev.id ?? turn.id,
        steps: [...prev.steps, ...turn.steps],
      };
      continue;
    }

    if (
      prev &&
      isUntitledBuilderTurn(prev) &&
      !prev.card &&
      Array.isArray(prev.steps) &&
      prev.steps.length > 0 &&
      isActivityStep(prev.steps[prev.steps.length - 1]) &&
      (isBackgroundActivityTurn(turn) ||
        (prev.steps[prev.steps.length - 1].kind === "group" &&
          isUntitledBuilderTurn(turn) &&
          Array.isArray(turn.steps) &&
          turn.steps.length > 0 &&
          isMergeableContinuationStep(turn.steps[0])))
    ) {
      merged[merged.length - 1] = {
        ...prev,
        ...(turn.card ? { card: turn.card } : {}),
        steps: [...prev.steps, ...turn.steps],
      };
      continue;
    }

    merged.push(turn);
  }

  return merged;
}

function lowercaseLeading(label) {
  if (!label) return "";
  return label.charAt(0).toLowerCase() + label.slice(1);
}

function extractStageContext(steps) {
  for (let i = steps.length - 1; i >= 0; i -= 1) {
    const step = steps[i];
    if (typeof step?.stage === "string" && step.stage.trim()) {
      return step.stage.trim();
    }
    if (typeof step?.text === "string") {
      const match = STAGE_LINE_RE.exec(step.text.trim());
      if (match?.[1]) return lowercaseLeading(match[1].trim());
    }
  }
  return null;
}

const WORK_STEP_KINDS = new Set(["tool", "file", "json"]);

function isCompletedWorkStep(step) {
  if (!step || !WORK_STEP_KINDS.has(step.kind)) return false;
  return (
    step.state !== "failed" &&
    step.state !== "running" &&
    step.state !== "interrupted"
  );
}

const GENERIC_STEP_IDENTITIES = new Set(["", "tool", "step"]);

// Default-deny allowlist of single-target idempotent builder validation/seal tools.
// Any tool NOT on this list can only count as recovered when BOTH the failed step
// and a later completed step carry the same non-empty normalized target/args, so
// multi-target write tools (edit_scenario, define_tool, change_data, import_rows,
// submit_scenario, run_command, label-only "Edit", etc.) never hide failures.
const SINGLETON_RECOVERY_TOOL_KEYS = new Set([
  "check_design",
  "seal_design",
  "finish_design",
  "finish_build",
  "validate_env",
  "validate_design",
  "validate_world",
  "validate_suite",
  "save_world",
  "check_world",
  "verify_world",
  "check_suite",
  "verify_suite",
  "prove_suite",
  "verify_scenarios",
  "preview_materialization",
  "configure_materialization",
  "finalize_materialized_suite",
  "seal_suite",
  "seal_environment",
  "seal_env",
  "check_environment",
  "check_env",
  "submit_contract",
  "seed",
]);

const MCP_TOOL_PREFIX_RE = /^mcp__.+?__/i;

function normalizeToken(value) {
  return String(value || "")
    .trim()
    .replace(MCP_TOOL_PREFIX_RE, "")
    .toLowerCase()
    .replace(/[\s-]+/g, "_");
}

function stepTargetKey(step) {
  if (!step || typeof step !== "object") return "";
  for (const field of [
    "target",
    "path",
    "command",
    "scenario_key",
    "scenario",
    "file",
  ]) {
    const val = step[field];
    if (typeof val === "string" && val.trim()) {
      return val.trim().toLowerCase();
    }
  }
  const args = step.args ?? step.input;
  if (typeof args === "string" && args.trim()) {
    return args.trim().toLowerCase();
  }
  if (args && typeof args === "object" && !Array.isArray(args)) {
    const keys = Object.keys(args).sort();
    if (keys.length > 0) {
      return keys
        .map((k) => `${k}=${String(args[k] ?? "").trim().toLowerCase()}`)
        .join("&");
    }
  }
  return "";
}

function normalizedStepIdentity(step) {
  if (!step) return "";
  const toolKey = normalizeToken(step.tool || step.label || "");
  const target = stepTargetKey(step);

  if (step.kind === "file") {
    return target ? `file::${target}` : "";
  }
  if (GENERIC_STEP_IDENTITIES.has(toolKey)) {
    return "";
  }
  if (target) {
    return `${toolKey}::${target}`;
  }
  if (SINGLETON_RECOVERY_TOOL_KEYS.has(toolKey)) {
    return toolKey;
  }
  return "";
}

/**
 * Partition failed steps into recovered (a later completed work step in the
 * same group shares the failed step's normalized tool+target identity) vs unrecovered.
 */
function partitionFailedSteps(list) {
  const lastCompletedByKey = new Map();
  for (let i = 0; i < list.length; i += 1) {
    const step = list[i];
    if (!isCompletedWorkStep(step)) continue;
    const key = normalizedStepIdentity(step);
    if (key) lastCompletedByKey.set(key, i);
  }

  const recovered = [];
  const unrecovered = [];
  for (let i = 0; i < list.length; i += 1) {
    const step = list[i];
    if (step?.state !== "failed") continue;
    const key = normalizedStepIdentity(step);
    const laterCompletedIdx = key ? lastCompletedByKey.get(key) : undefined;
    if (laterCompletedIdx !== undefined && laterCompletedIdx > i) {
      recovered.push(step);
    } else {
      unrecovered.push(step);
    }
  }
  return { recovered, unrecovered };
}

export function summarizeStepGroup(steps, { turnFailed = false } = {}) {
  const list = Array.isArray(steps) ? steps : [];
  const count = list.length;
  const stepWord = count === 1 ? "step" : "steps";
  const runningSteps = list.filter((step) => step?.state === "running");
  const failedSteps = list.filter((step) => step?.state === "failed");
  const interruptedSteps = list.filter((step) => step?.state === "interrupted");
  const { recovered: recoveredFailures, unrecovered: unrecoveredFailures } =
    partitionFailedSteps(list);
  const currentStep = runningSteps[runningSteps.length - 1] || null;
  const lastFailedStep = failedSteps[failedSteps.length - 1] || null;
  const activeFailedStep =
    unrecoveredFailures[unrecoveredFailures.length - 1] || lastFailedStep;
  const stage = extractStageContext(list);

  if (runningSteps.length > 0) {
    const activeLabel = stepDisplayName(currentStep);
    const hasUnrecovered = unrecoveredFailures.length > 0;
    const retriedCount = hasUnrecovered ? 0 : recoveredFailures.length;
    const failedLabel = hasUnrecovered ? stepDisplayName(activeFailedStep) : "";
    const rawDetail = hasUnrecovered
      ? activeFailedStep?.result || activeFailedStep?.note || ""
      : "";
    const failedDetail = hasUnrecovered
      ? rawDetail
        ? `${failedLabel}: ${rawDetail}`
        : failedLabel
      : "";
    return {
      count,
      status: "running",
      currentStep,
      failedStep: hasUnrecovered ? activeFailedStep : null,
      failedCount: unrecoveredFailures.length,
      retriedCount,
      interruptedCount: interruptedSteps.length,
      stage,
      summary: hasUnrecovered
        ? `Running ${count} ${stepWord} · ${unrecoveredFailures.length} failed · ${activeLabel}`
        : retriedCount > 0
          ? `Running ${count} ${stepWord} · ${retriedCount} retried · ${activeLabel}`
          : `Running ${count} ${stepWord} · ${activeLabel}`,
      failedDetail,
    };
  }

  if (failedSteps.length > 0) {
    const allStepsRecovered =
      interruptedSteps.length === 0 &&
      unrecoveredFailures.length === 0 &&
      recoveredFailures.length > 0;

    if (allStepsRecovered && !turnFailed) {
      const retriedCount = recoveredFailures.length;
      return {
        count,
        status: "completed",
        currentStep: null,
        failedStep: null,
        failedCount: 0,
        retriedCount,
        interruptedCount: 0,
        stage,
        summary: stage
          ? `Ran ${count} ${stepWord} · ${retriedCount} retried · ${stage}`
          : `Ran ${count} ${stepWord} · ${retriedCount} retried`,
        failedDetail: "",
      };
    }

    // P2-4: Every failed step inside this group recovered, but the turn itself later
    // errored. Keep turn-level failure styling without blaming an already-recovered step.
    if (allStepsRecovered && turnFailed) {
      const retriedCount = recoveredFailures.length;
      return {
        count,
        status: "failed",
        currentStep: null,
        failedStep: null,
        failedCount: 0,
        retriedCount,
        interruptedCount: 0,
        stage,
        summary: `Ran ${count} ${stepWord} · ${retriedCount} retried · turn failed`,
        failedDetail: "",
      };
    }

    const reportedFailedCount =
      unrecoveredFailures.length > 0
        ? unrecoveredFailures.length
        : failedSteps.length;
    const failedLabel = stepDisplayName(activeFailedStep);
    return {
      count,
      status: "failed",
      currentStep: null,
      failedStep: activeFailedStep,
      failedCount: reportedFailedCount,
      retriedCount: 0,
      interruptedCount: interruptedSteps.length,
      stage,
      summary: `Ran ${count} ${stepWord} · ${reportedFailedCount} failed · ${failedLabel}`,
      failedDetail: activeFailedStep?.result || activeFailedStep?.note || "",
    };
  }

  if (interruptedSteps.length > 0) {
    return {
      count,
      status: "interrupted",
      currentStep: null,
      failedStep: null,
      failedCount: 0,
      retriedCount: 0,
      interruptedCount: interruptedSteps.length,
      stage,
      summary: `Ran ${count} ${stepWord} · ${interruptedSteps.length} didn't finish`,
      failedDetail: "",
    };
  }

  return {
    count,
    status: "completed",
    currentStep: null,
    failedStep: null,
    failedCount: 0,
    retriedCount: 0,
    interruptedCount: 0,
    stage,
    summary: stage
      ? `Ran ${count} ${stepWord} · ${stage}`
      : `Ran ${count} ${stepWord}`,
    failedDetail: "",
  };
}
