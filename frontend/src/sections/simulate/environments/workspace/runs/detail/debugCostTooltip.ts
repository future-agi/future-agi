export interface DebugAnalysisCost {
  status: "estimated" | "actual" | "unavailable";
  credits: number | null;
  creditsMax: number | null;
  callsCount: number;
  alreadyRun: boolean;
}

export interface DebugAnalysisTooltipInput {
  canRun: boolean;
  live: boolean;
  debugBlocked: string | null;
  analysis?: {
    isWorking?: boolean;
    cost?: DebugAnalysisCost | null;
  } | null;
}

/**
 * Format an AI credit figure for compact UI copy: whole numbers stay clean
 * ("24", "1,200"), small fractional figures keep one decimal ("0.5").
 */
export function formatCredits(value: number): string {
  if (!Number.isFinite(value)) return "0";
  const rounded =
    Math.abs(value) >= 10 || Number.isInteger(value)
      ? Math.round(value)
      : Math.round(value * 10) / 10;
  return rounded.toLocaleString();
}

export function formatCreditsWithUnit(value: number): string {
  const formatted = formatCredits(value);
  return `${formatted} ${formatted === "1" ? "credit" : "credits"}`;
}

/**
 * Tooltip text for the run header's "Debug failures" button.
 *
 * Refusal reasons take precedence. When the run is eligible, shows either the
 * estimated AI credit range before running or "Already analysed · free to view"
 * once analysis has run.
 */
export function debugFailuresTooltip({
  canRun,
  live,
  debugBlocked,
  analysis,
}: DebugAnalysisTooltipInput): string {
  if (!canRun || live) return "";
  if (debugBlocked) return debugBlocked;

  const cost = analysis?.cost;
  if (!cost) return "";

  if (cost.alreadyRun) {
    if (analysis?.isWorking) {
      return "Analysis in progress · free to view";
    }
    return "Already analysed · free to view";
  }

  if (cost.status !== "estimated" || cost.credits == null) {
    return "";
  }

  const callLabel = `${cost.callsCount} ${cost.callsCount === 1 ? "call" : "calls"}`;
  if (cost.creditsMax != null && cost.creditsMax !== cost.credits) {
    return `Estimated ${formatCredits(cost.credits)}–${formatCredits(cost.creditsMax)} credits · ${callLabel}`;
  }
  return `Estimated ${formatCreditsWithUnit(cost.credits)} · ${callLabel}`;
}
