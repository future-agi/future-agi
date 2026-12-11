import { LIVE_RUN_STATUS } from "src/api/simulate-environments/liveRun";
import {
  RUN_COST_NOT_IN_TOTAL_STATUS,
  RUN_COST_STATE,
} from "src/api/simulate-environments/runCost";
import { dsSize } from "src/theme/ds-tokens";

export const LIVE_RUN_VIEW_MODE = Object.freeze({
  LIVE: "live",
  RESULTS: "results",
});

export const TERMINAL_RUN_STATUS_META = Object.freeze({
  [LIVE_RUN_STATUS.COMPLETED]: Object.freeze({
    status: LIVE_RUN_STATUS.COMPLETED,
    role: "neutral",
    label: "Completed",
  }),
  [LIVE_RUN_STATUS.STOP_REQUESTED]: Object.freeze({
    status: LIVE_RUN_STATUS.STOP_REQUESTED,
    role: "warning",
    label: "Stop requested",
  }),
  [LIVE_RUN_STATUS.STOPPED]: Object.freeze({
    status: LIVE_RUN_STATUS.STOPPED,
    role: "neutral",
    label: "Stopped",
  }),
  [LIVE_RUN_STATUS.STOP_UNCONFIRMED]: Object.freeze({
    status: LIVE_RUN_STATUS.STOP_UNCONFIRMED,
    role: "warning",
    label: "Stop not confirmed",
  }),
  [LIVE_RUN_STATUS.CLEANUP_FAILED]: Object.freeze({
    status: LIVE_RUN_STATUS.CLEANUP_FAILED,
    role: "danger",
    label: "Cleanup failed",
  }),
  [LIVE_RUN_STATUS.FAILED]: Object.freeze({
    status: LIVE_RUN_STATUS.FAILED,
    role: "danger",
    label: "Failed",
  }),
  [LIVE_RUN_STATUS.INTERRUPTED]: Object.freeze({
    status: LIVE_RUN_STATUS.INTERRUPTED,
    role: "warning",
    label: "Interrupted",
  }),
});

export const RUN_COST_STATE_META = Object.freeze({
  [RUN_COST_STATE.PROVISIONAL]: Object.freeze({
    status: RUN_COST_STATE.PROVISIONAL,
    role: "warning",
    label: "Provisional",
    inlineLabel: "provisional",
  }),
  [RUN_COST_STATE.FINAL]: Object.freeze({
    status: RUN_COST_STATE.FINAL,
    role: "success",
    label: "Final",
    inlineLabel: "final",
  }),
});

export const RUN_COST_ACTION_LABELS = Object.freeze({
  voice_call: "Voice calls",
  voice_sim_minutes: "Voice simulation",
  text_call: "Text conversations",
  text_sim_tokens: "Text simulation",
  grading: "Evaluations",
  evals: "Evaluations",
  ai_credits: "Evaluations",
  sandbox: "Hosted sandbox",
  sandbox_seconds: "Hosted sandbox",
  analysis: "Failure analysis",
});

export const RUN_COST_UNIT_LABELS = Object.freeze({
  minutes: Object.freeze({ singular: "min", plural: "min", rateUnit: "min" }),
  min: Object.freeze({ singular: "min", plural: "min", rateUnit: "min" }),
  tokens: Object.freeze({
    singular: "token",
    plural: "tokens",
    rateUnit: "token",
  }),
  trials: Object.freeze({
    singular: "trial",
    plural: "trials",
    rateUnit: "trial",
  }),
  calls: Object.freeze({ singular: "call", plural: "calls", rateUnit: "call" }),
  seconds: Object.freeze({ singular: "s", plural: "s", rateUnit: "s" }),
  scenarios: Object.freeze({
    singular: "scenario",
    plural: "scenarios",
    rateUnit: "scenario",
  }),
});

export const RUN_COST_NOT_IN_TOTAL_STATUS_LABELS = Object.freeze({
  [RUN_COST_NOT_IN_TOTAL_STATUS.BILLED_BY_PROVIDER]:
    "Billed by provider · your account",
  [RUN_COST_NOT_IN_TOTAL_STATUS.CUSTOMER_HOSTED]: "Your host · not charged",
  [RUN_COST_NOT_IN_TOTAL_STATUS.PENDING]: "Pending provider report",
  [RUN_COST_NOT_IN_TOTAL_STATUS.NOT_CHARGED]: "Not charged",
});

export const RUN_COST_COPY = Object.freeze({
  header: Object.freeze({
    defaultRunLabel: "Run",
    runLabelPrefix: "Run",
    backAriaLabel: "Back",
    shareLabel: "Share",
    shareAriaLabel: "Share run results",
    passRateSuffix: "passed",
    noScoredLabel: "No scored trials",
    creditsTooltipProvisional:
      "Provisional until usage is sealed and provider usage settles. Click for breakdown.",
    creditsTooltipFinal: "See the exact cost breakdown",
    costUnavailable: "Cost unavailable",
    costUnavailableTooltip: "Couldn’t load cost details for this run.",
    unfinishedLabel: "unfinished",
    interruptedLabel: "interrupted",
    notStartedLabel: "not started",
    notScoredLabel: "not scored",
    passedLabel: "passed",
    failedLabel: "failed",
  }),
  drawer: Object.freeze({
    titlePrefix: "Cost",
    closeAriaLabel: "Close",
    refreshLabel: "Refresh",
    refreshAriaLabel: "Refresh run cost",
    provisionalFallbackReason:
      "Provisional until usage is sealed and provider usage settles.",
    finalFallbackReason: "Final metered usage for this run.",
    byActionTitle: "By action",
    byActionNote: "Actual metered usage",
    byActionEmpty: "No metered actions recorded for this run.",
    byActionColumns: Object.freeze({
      action: "Action",
      share: "Share",
      quantity: "Quantity",
      rate: "Rate",
      credits: "Credits",
    }),
    totalRowLabel: "Total",
    notInTotalTitle: "Not in the total",
    notInTotalNote: "Billed outside Future AGI or not charged",
    notInTotalEmpty: "No external or unbilled items for this run.",
    notInTotalColumns: Object.freeze({
      item: "Item",
      status: "Status",
      amount: "Amount",
    }),
    historyTitle: "Cost history",
    historyNote: "Each event is charged once",
    historyEmpty: "No cost events recorded yet.",
    historyColumns: Object.freeze({
      when: "When",
      event: "Event",
      credits: "Credits",
    }),
    policyFootnote:
      "Non-agent failures, unmeasured scenarios, and unstarted trials aren’t charged.",
    errorTitle: "Couldn’t load run cost",
    errorBody: "Try again in a moment.",
    retryLabel: "Retry",
    emptyTitle: "No cost data yet",
    emptyBody: "Metered usage will appear here once recorded.",
  }),
});

export const RUN_COST_DRAWER_WIDTH = Object.freeze({
  xs: "100%",
  md: dsSize.drawer.lg,
});

const CREDITS_FORMATTER = new Intl.NumberFormat("en-US", {
  maximumFractionDigits: 2,
});

const RATE_FORMATTER = new Intl.NumberFormat("en-US", {
  maximumFractionDigits: 4,
});

const QUANTITY_FORMATTER = new Intl.NumberFormat("en-US", {
  maximumFractionDigits: 1,
});

const USD_FORMATTER = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

export function formatCreditsNumber(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "0";
  }
  const normalized = Object.is(value, -0) ? 0 : value;
  return CREDITS_FORMATTER.format(normalized);
}

export function formatCreditsWithUnit(value) {
  const numeric =
    typeof value === "number" && Number.isFinite(value) ? value : 0;
  const noun = Math.abs(numeric) === 1 ? "credit" : "credits";
  return `${formatCreditsNumber(numeric)} ${noun}`;
}

export function formatCostHeaderLabel(cost) {
  if (!cost || typeof cost.credits_total !== "number") return null;
  const stateMeta =
    RUN_COST_STATE_META[cost.state] ??
    RUN_COST_STATE_META[RUN_COST_STATE.PROVISIONAL];
  return `${formatCreditsWithUnit(cost.credits_total)} · ${stateMeta.inlineLabel}`;
}

export function formatEvaluatedOfRequested(evaluated, requested) {
  return `${formatCreditsNumber(evaluated)} evaluated of ${formatCreditsNumber(requested)} requested`;
}

export function formatActionLabel(action) {
  if (!action) return "";
  if (RUN_COST_ACTION_LABELS[action]) {
    return RUN_COST_ACTION_LABELS[action];
  }
  return String(action)
    .replace(/[-_]+/g, " ")
    .replace(/^\w/, (character) => character.toUpperCase());
}

export function formatActionQuantity(quantity, unit) {
  if (typeof quantity !== "number" || !Number.isFinite(quantity)) {
    return "—";
  }
  const normalizedUnit = String(unit || "").toLowerCase();
  if (normalizedUnit === "tokens" && quantity >= 1000) {
    return `${QUANTITY_FORMATTER.format(quantity / 1000)}K tokens`;
  }
  const unitMeta = RUN_COST_UNIT_LABELS[normalizedUnit];
  if (unitMeta) {
    const unitLabel =
      Math.abs(quantity) === 1 ? unitMeta.singular : unitMeta.plural;
    return `${QUANTITY_FORMATTER.format(quantity)} ${unitLabel}`;
  }
  return unit
    ? `${QUANTITY_FORMATTER.format(quantity)} ${unit}`
    : QUANTITY_FORMATTER.format(quantity);
}

export function formatActionRate(rate, unit) {
  if (typeof rate !== "number" || !Number.isFinite(rate)) {
    return "—";
  }
  const normalizedUnit = String(unit || "").toLowerCase();
  const rateUnit = RUN_COST_UNIT_LABELS[normalizedUnit]?.rateUnit || unit;
  return rateUnit
    ? `${RATE_FORMATTER.format(rate)} / ${rateUnit}`
    : RATE_FORMATTER.format(rate);
}

export function formatSharePercent(share) {
  const clamped = Math.max(
    0,
    Math.min(
      1,
      typeof share === "number" && Number.isFinite(share) ? share : 0,
    ),
  );
  return `${Math.round(clamped * 100)}%`;
}

export function formatNotInTotalStatus(status) {
  return (
    RUN_COST_NOT_IN_TOTAL_STATUS_LABELS[status] ||
    String(status || "")
      .replace(/[-_]+/g, " ")
      .replace(/^\w/, (character) => character.toUpperCase())
  );
}

export function formatNotInTotalAmount(amount, currency) {
  if (typeof amount !== "number" || !Number.isFinite(amount)) {
    return "—";
  }
  if (!currency) {
    return formatCreditsNumber(amount);
  }
  const upperCurrency = String(currency).toUpperCase();
  if (upperCurrency === "USD") {
    return USD_FORMATTER.format(amount);
  }
  try {
    return new Intl.NumberFormat("en-US", {
      style: "currency",
      currency: upperCurrency,
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    }).format(amount);
  } catch {
    return `${upperCurrency} ${amount.toFixed(2)}`;
  }
}

export function formatCostTimestamp(isoTimestamp) {
  if (!isoTimestamp) return "—";
  const parsed = new Date(isoTimestamp);
  if (Number.isNaN(parsed.getTime())) return "—";
  return parsed.toLocaleString("en-US", {
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

export function sumByActionCredits(byAction = []) {
  if (!Array.isArray(byAction)) return 0;
  return byAction.reduce(
    (sum, row) =>
      sum +
      (typeof row?.credits === "number" && Number.isFinite(row.credits)
        ? row.credits
        : 0),
    0,
  );
}
