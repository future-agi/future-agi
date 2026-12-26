import {
  creditsFromCents,
  formatRunCredits,
  formatRunCreditsWithUnit,
} from "src/api/simulate-environments/runCost";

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
 * Tooltip text for the run header's "Debug failures" button.
 *
 * Refusal reasons take precedence. When the run is eligible, shows either the
 * estimated credit range before running (the API counts it in cents) or
 * "Already analysed · free to view" once analysis has run.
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
  const credits = creditsFromCents(cost.credits);
  if (cost.creditsMax != null && cost.creditsMax !== cost.credits) {
    return `Estimated ${formatRunCredits(credits)}–${formatRunCredits(creditsFromCents(cost.creditsMax))} credits · ${callLabel}`;
  }
  return `Estimated ${formatRunCreditsWithUnit(credits)} · ${callLabel}`;
}
