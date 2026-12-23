import { AGENT_TYPES } from "src/sections/agents/constants";
import {
  SCENARIO_RESULT_META,
  SCORING_STATUS,
  STATUS_META,
} from "../../runs.constants";

// Trace-table vocabulary and grouping logic, ported from the designer's
// TraceTable. Kept colour-free (colours are theme tokens named by status role,
// resolved in the components); this module is pure data + pure functions so the pickers,
// the table body and the tests read one source of truth.

/*
  Column picker vocabulary. `defaultOn` is what shows on first load: the run's
  own outcome (Run details), the differentiating persona and the system metrics
  read a run at a glance; the restated Scenario column starts hidden. The run's
  evaluations aren't listed here: they come from the calls API, and the picker
  offers each one on its own.
*/
export const CHECKBOX_COL_WIDTH = 44;
export const CALL_DETAILS_COL_WIDTH = 360;

export const TRACE_COLUMNS = [
  {
    key: "callDetails",
    label: "Run details",
    defaultOn: true,
    width: CALL_DETAILS_COL_WIDTH,
    group: "Run details",
  },
  {
    key: "persona",
    label: "Persona",
    defaultOn: true,
    width: 200,
    group: "Scenario details",
  },
  {
    key: "scenario",
    label: "Scenario",
    defaultOn: true,
    width: 420,
    group: "Scenario details",
  },
  {
    key: "situation",
    label: "Situation",
    defaultOn: false,
    width: 420,
    group: "Scenario details",
  },
  {
    key: "subGoals",
    label: "Sub-goals",
    defaultOn: false,
    width: 320,
    group: "Scenario details",
  },
  {
    key: "idealOutcome",
    label: "Ideal outcome",
    defaultOn: false,
    width: 420,
    group: "Scenario details",
  },
  {
    key: "conversationBranch",
    label: "Conversation branch",
    defaultOn: false,
    width: 320,
    group: "Scenario details",
  },
  {
    key: "backgroundNoise",
    label: "Background noise",
    defaultOn: true,
    width: 170,
    group: "Scenario details",
  },
  {
    key: "csat",
    label: "CSAT",
    defaultOn: true,
    width: 84,
    group: "System metrics",
  },
  {
    key: "turns",
    label: "Turns",
    defaultOn: true,
    width: 92,
    group: "System metrics",
  },
  {
    key: "latency",
    label: "Latency",
    defaultOn: true,
    width: 96,
    group: "System metrics",
  },
  {
    key: "stopLatency",
    label: "Stop latency",
    defaultOn: true,
    width: 140,
    group: "System metrics",
  },
  {
    key: "aiInterruptions",
    label: "AI interruptions",
    defaultOn: true,
    width: 150,
    group: "System metrics",
  },
  {
    key: "tokens",
    label: "Tokens",
    defaultOn: true,
    width: 96,
    group: "System metrics",
  },
  {
    key: "subGoalEvals",
    label: "Sub-goal Results",
    defaultOn: false,
    group: "Sub-goal Results",
  },
];

// Columns a chat run has no data for: interruptions and background noise only happen on a voice call.
export const VOICE_ONLY_COLUMNS = new Set([
  "aiInterruptions",
  "stopLatency",
  "backgroundNoise",
]);

// A chat run has no voice metrics. Without the run's agent type, its calls
// decide.
export const isChatRun = (agentType, calls) =>
  agentType
    ? agentType === AGENT_TYPES.CHAT
    : calls.length > 0 &&
      calls.every((t) => t.simulationCallType === AGENT_TYPES.CHAT);

// A group's numeric columns, in order: the field its aggregate reads, and how
// that figure shows.
export const GROUP_METRIC_COLUMNS = [
  { key: "csat", field: "csat", metric: "csat" },
  { key: "turns", field: "turns", metric: "turns" },
  { key: "latency", field: "latency", suffix: "ms", metric: "latency" },
  { key: "stopLatency", field: "stopLatency", suffix: "ms" },
  { key: "aiInterruptions", field: "aiInterruptions" },
  { key: "tokens", field: "tokens", aggregation: "Total" },
];

// Whether any of these calls still waits on this eval's grade.
export const evalGrading = (calls, evalId) =>
  calls.some((t) =>
    t.evalResults?.some(
      (r) => r.id === evalId && r.status === SCORING_STATUS.PENDING,
    ),
  );

// Every group closed: the table's starting state, and Collapse all. Expand all
// sets `all`; `expanded` holds the labels opened.
export const CLOSED_GROUP_VIEW = { all: false, expanded: new Set() };

export const defaultTraceColumns = () =>
  new Set(TRACE_COLUMNS.filter((c) => c.defaultOn).map((c) => c.key));

/*
  Only truly bad values get called out so red stays rare and meaningful. CSAT is
  on the 0–10 scale (bad ≤ 4); the rest are highIsBad thresholds pitched at the
  worst ~10–15% of each metric.
*/
export const METRIC_THRESHOLDS = {
  csat: { direction: "lowIsBad", bad: 4 },
  turns: { direction: "highIsBad", bad: 12 },
  latency: { direction: "highIsBad", bad: 550 },
  tokens: { direction: "highIsBad", bad: 6000 },
};

export const isBad = (metric, value, options = {}) => {
  if (metric === "latency" && (options?.chatRun || options?.isBenchmark)) {
    return false;
  }
  const spec = METRIC_THRESHOLDS[metric];
  if (!spec || value == null || Number.isNaN(value)) return false;
  return spec.direction === "lowIsBad" ? value <= spec.bad : value >= spec.bad;
};

/*
  Group-by axes, keyed by the server's `group_by` value: the Scenarios tab's
  axes (read from each call's authored scenario) plus the run's own status.
*/
export const GROUPINGS = [
  { id: "goal", label: "Use case", icon: "solar:target-linear" },
  { id: "sub_goal", label: "Sub-goal", icon: "solar:map-linear" },
  { id: "accent", label: "Accent", icon: "solar:soundwave-linear" },
  { id: "age", label: "Age", icon: "solar:user-rounded-linear" },
  { id: "attack", label: "Attack", icon: "solar:shield-warning-linear" },
  { id: "task", label: "Task", icon: "solar:checklist-minimalistic-linear" },
  { id: "status", label: "Status", icon: "solar:check-circle-linear" },
  { id: "", label: "No grouping", icon: "solar:list-linear" },
];

// Only on runs whose calls have planned actors, as the Actor filter is.
export const ACTOR_GROUPING = {
  id: "actor",
  label: "Actor",
  icon: "solar:users-group-rounded-linear",
};

export const STATUS_CHIPS = [
  { id: "all", label: "All", role: null },
  { id: "queued", label: "Queued", role: null },
  { id: "in_progress", label: "In progress", role: "info" },
  { id: "failed", label: "Failed", role: "danger" },
  { id: "error", label: "Error", role: "warning" },
  // Stopped by the user: neither an error nor a failure.
  { id: "cancelled", label: STATUS_META.cancelled.label, role: null },
  { id: "inconclusive", label: "Inconclusive", role: null },
  { id: "no_score", label: STATUS_META.no_score.label, role: null },
  { id: "passed", label: "Passed", role: "success" },
];

// The quick filter once the server counts scenarios: each chip counts
// scenarios with that result across their trials.
export const SCENARIO_CHIPS = [
  { id: "all", label: "All", role: null },
  ...["running", "failed", "flaky", "passed", "not_scored"].map((id) => {
    const { role, label } = SCENARIO_RESULT_META[id];
    return { id, label, role: role === "neutral" ? null : role };
  }),
];

export const neutralCheckboxSx = {
  color: "text.disabled",
  "&.Mui-checked": { color: "text.primary" },
  "&.MuiCheckbox-indeterminate": { color: "text.primary" },
};

export const TOOLBAR_COMPACT = "@container (max-width: 1240px)";

export const toolbarButtonSx = {
  minWidth: 0,
  flexShrink: 0,
  whiteSpace: "nowrap",
};

export const compactHiddenSx = { [TOOLBAR_COMPACT]: { display: "none" } };

// The head row stays pinned while the calls scroll and the group rows pin just
// below it, so they need its height. Both measured in the browser.
export const HEAD_ROW_PX = 44;
export const GROUP_ROW_PX = 57;
// The band naming each column group, pinned above the head row.
export const GROUP_BAND_PX = 28;

// The checkbox column stays on the left edge while the table scrolls sideways.
// Opaque, so the cells scrolling under it don't show through; each row sets
// its own z-index (head and band above group rows, group rows above calls).
export const pinnedLeftSx = {
  position: "sticky",
  left: 0,
  bgcolor: "background.paper",
};

// Right hairline on the last sticky-left column, drawn as a shadow so it
// overlaps the next column's left divider rather than doubling it.
export const pinnedEdgeSx = {
  boxShadow: (theme) => `1px 0 0 ${theme.palette.divider}`,
};

// Fixed width for the Run details column across band, header, group and call rows.
export const callDetailsWidthSx = {
  width: CALL_DETAILS_COL_WIDTH,
  minWidth: CALL_DETAILS_COL_WIDTH,
  maxWidth: CALL_DETAILS_COL_WIDTH,
};

export const bandCellSx = {
  typography: "s3",
  fontWeight: 500,
  color: "text.subtitle",
  whiteSpace: "nowrap",
  bgcolor: "background.paper",
  height: GROUP_BAND_PX,
  position: "sticky",
  top: 0,
  zIndex: 3,
  py: 0,
  borderBottom: "1px solid",
  borderColor: "divider",
  "&:not(:first-of-type)": { borderLeft: "1px solid", borderColor: "divider" },
};

// Shared cell sx. A hairline left border between columns and a bottom divider per
// row give the table its grid without a heavy outline.
export const headCellSx = {
  typography: "s2",
  fontWeight: "fontWeightMedium",
  color: "text.secondary",
  whiteSpace: "nowrap",
  bgcolor: "background.paper",
  height: HEAD_ROW_PX,
  position: "sticky",
  top: 0,
  zIndex: 3,
  py: 0,
  borderBottom: "1px solid",
  borderColor: "divider",
  "&:not(:first-of-type)": { borderLeft: "1px solid", borderColor: "divider" },
};
export const numCellSx = {
  verticalAlign: "top",
  py: 1.5,
  typography: "s2",
  color: "text.secondary",
  fontVariantNumeric: "tabular-nums",
  borderBottom: "1px solid",
  borderColor: "divider",
  "&:not(:first-of-type)": { borderLeft: "1px solid", borderColor: "divider" },
};
export const bodyCellSx = {
  verticalAlign: "top",
  py: 1.5,
  borderBottom: "1px solid",
  borderColor: "divider",
  "&:not(:first-of-type)": { borderLeft: "1px solid", borderColor: "divider" },
};

export const OUTCOME_LABELS = Object.fromEntries(
  STATUS_CHIPS.filter((chip) => chip.id !== "all").map((chip) => [
    chip.id,
    chip.label,
  ]),
);

// Call outcomes share their labels with the filters. `role` is the status role
// (render it with StatusBadge); `color` is the same role as a text token.
export function runOutcome(status) {
  const meta = STATUS_META[status] || STATUS_META.unmeasured;
  const chip = STATUS_CHIPS.find((c) => c.id === status);
  const role = chip?.role ?? meta.role;
  return {
    label: OUTCOME_LABELS[status] || OUTCOME_LABELS.inconclusive,
    role,
    color: `status.${role}.fg`,
  };
}

// Calls refused by the per-run or workspace usage gate never started and are
// not charged; render them as "Not started" rather than as an error or unmeasured.
export const isCallNotStarted = (task) =>
  task?.failureCode === "usage_exhausted";

export function callRowOutcome(task) {
  if (isCallNotStarted(task)) {
    return {
      status: "not_started",
      label: STATUS_META.not_started.label,
      role: STATUS_META.not_started.role,
      color: `status.${STATUS_META.not_started.role}.fg`,
    };
  }
  const outcome = runOutcome(task?.status);
  return { ...outcome, status: task?.status };
}

export const REQUIRED_EVAL_COPY = {
  flag: (names) =>
    names.length === 1
      ? `Required eval failed: ${names[0]}`
      : `${names.length} required evals failed`,
  tip: "A failing required eval fails the call, even when its sub-goals pass.",
  label: "Required eval failed",
  required: "Required",
};

export const CHECK_LINE_COPY = {
  from: "From",
  heading: { subGoals: "Sub-goals", evals: "Required evals" },
  failedOf: (failed, total, someApply) =>
    `${failed} of ${total}${someApply ? " that apply" : ""} failed`,
  flakyOf: (failed, flaky, total, someApply) =>
    `${failed ? `${failed} failed · ` : ""}${flaky} flaky of ${total}${someApply ? " that apply" : ""}`,
  // The row's trial chips: every trial pooled, or one trial's own sub-goals.
  allTrials: "All",
  allTrialsTip: "All trials",
  trialTip: (n, outcome) => `Trial ${n}, ${outcome}`,
  trialsLine: ({ met, failed, total, failedIn = [] }) => {
    const graded = met + failed;
    const parts = [`Met in ${met} of ${graded} trials`];
    if (failedIn.length)
      parts.push(
        `failed in trial${failedIn.length > 1 ? "s" : ""} ${failedIn.join(", ")}`,
      );
    if (total > graded)
      parts.push(
        `${total - graded} trial${total - graded > 1 ? "s" : ""} not graded`,
      );
    return parts.join(" · ");
  },
  passedOf: (kind, passed, total, someApply) =>
    `${passed} of ${total}${someApply ? " that apply" : ""} ${kind === "subGoals" ? "met" : "passed"}`,
  allPassed: (kind, total, someApply) =>
    `all ${total}${someApply ? " that apply" : ""} ${kind === "subGoals" ? "met" : "passed"}`,
  noneApply: (total) =>
    total === 1 ? "does not apply" : `none of ${total} apply`,
  notEvaluated: "not evaluated",
  notScored: (n) => `${n} couldn't score`,
  notMeasured: (n) => `${n} not measured`,
  waitingAll: (total) => `${total} waiting`,
  showMore: "Show all",
  showLess: "Hide",
  noSubGoals: "No sub-goals",
  critical: "critical",
  state: {
    failed: "Failed",
    flaky: "Flaky",
    passed: "Passed",
    inconclusive: "Inconclusive",
    unmeasured: "Unmeasured",
    not_applicable: "Not applicable",
    not_scored: "Couldn't score",
    waiting: "Waiting",
  },
};

// The free-text columns stay narrow so a collapsed table (one count per group)
// doesn't stretch; long text is cut at four lines — the drawer has the rest.
export const TEXT_COL_WIDTH = { long: 260, short: 200 };

// The head width of each fixed column.
export const TRACE_HEAD_WIDTH = {
  callDetails: CALL_DETAILS_COL_WIDTH,
  persona: 200,
  scenario: TEXT_COL_WIDTH.long,
  situation: TEXT_COL_WIDTH.long,
  subGoals: TEXT_COL_WIDTH.long,
  idealOutcome: TEXT_COL_WIDTH.long,
  conversationBranch: TEXT_COL_WIDTH.short,
  backgroundNoise: 170,
  csat: 84,
  turns: 92,
  latency: 96,
  stopLatency: 140,
  aiInterruptions: 150,
  tokens: 120,
};

export const EVAL_COL_MIN_WIDTH = 150;

export const METRIC_COLUMN_KEYS = new Set(
  TRACE_COLUMNS.filter((c) => c.group === "System metrics").map((c) => c.key),
);

// Fixed, right-aligned width for numeric metric columns so they cannot expand
// and squeeze evaluation grader columns out of frame.
export const metricColWidthSx = (key) => {
  const width = TRACE_HEAD_WIDTH[key];
  if (!width || !METRIC_COLUMN_KEYS.has(key)) return null;
  return {
    width,
    minWidth: width,
    maxWidth: width,
    textAlign: "right",
  };
};

// The fixed columns a call row renders, in column order.
export const TRACE_CELL_KEYS = TRACE_COLUMNS.filter(
  (c) => c.key !== "subGoalEvals",
).map((c) => c.key);

// A call still in flight — its eval cells can only be waiting. `analyzing`
// is a finished conversation whose evals are grading (the chat path).
export const LIVE_CALL_STATUSES = new Set([
  "pending",
  "queued",
  "ongoing",
  "analyzing",
]);
export const isCallLive = (task) =>
  LIVE_CALL_STATUSES.has(task?.executionStatus);

// A sub-goal's verdict, as a call outcome.
export const subGoalOutcome = (goal) =>
  goal.result === "not_applicable" || goal.result === "unmeasured"
    ? { label: STATUS_META[goal.result].label, color: "text.disabled" }
    : runOutcome(
        goal.passed === true
          ? "passed"
          : goal.passed === false
            ? "failed"
            : "inconclusive",
      );

/** A sub-goal as the server names it, with its worker's name when it is one worker's own check. */
export const subGoalLabel = (goal) => goal.display_name;

/**
 * Summarizes a call's background noise setting from the v3 call payload.
 * Returns null when the call has no background noise metadata (e.g. text calls
 * or older runs without the field).
 * @param {?Object} task
 * @returns {?{ used: boolean, label: string, headline: string }}
 */
export const formatBackgroundNoise = (task) => {
  if (!task) return null;
  const on = task.backgroundNoiseOn;
  const label = (
    task.backgroundNoiseLabel ||
    task.backgroundNoise ||
    ""
  ).trim();
  if (on === true) {
    const display = label || "On";
    return {
      used: true,
      label: display,
      headline: label ? `Background noise: ${label}` : "Background noise: On",
    };
  }
  if (on === false) {
    const display = label || "Quiet line";
    return {
      used: false,
      label: display,
      headline: `Background noise: ${display}`,
    };
  }
  if (label) {
    const isQuiet = label.toLowerCase() === "quiet line";
    return {
      used: !isQuiet,
      label,
      headline: `Background noise: ${label}`,
    };
  }
  return null;
};
