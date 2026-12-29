import type { AgentFixRunDetailApi } from "src/generated/api-contracts/api.schemas";

// Whole credits ($1 each), up to the API's budget_credits maximum.
export const MAX_LINEAGE_CREDITS = 500;
export const BUDGET_PRESETS = [5, 10, 15, 25, 50, 100, 250, 500];
export const EXTRA_MINUTE_PRESETS = [15, 30, 60, 120, 240, 480, 1440];
export const DEFAULT_EXTRA_MINUTES = 60;

export interface PausedEpochLike {
  id?: string;
  state?: string | null;
  continuable?: boolean;
  spent_credits?: number;
  lineage_spent_credits?: number;
  lineage_budget_credits?: number;
  notify_me?: boolean;
  candidates?: AgentFixRunDetailApi["candidates"];
  request?: Partial<AgentFixRunDetailApi["request"]> | null;
  summary?: boolean;
}

export function isPausedEpoch(state?: string | null): boolean {
  return state === "out_of_budget" || state === "out_of_time";
}

export function currentBudgetCap(fix: PausedEpochLike): number {
  return Math.max(
    Number(fix.lineage_budget_credits ?? fix.request?.budget_credits ?? 0),
    Number(fix.lineage_spent_credits ?? fix.spent_credits ?? 0),
  );
}

export function budgetChoices(currentCap: number): number[] {
  const floor = Math.max(0, Math.ceil(currentCap));
  const choices = BUDGET_PRESETS.filter((n) => n > floor);
  if (!choices.length && floor < MAX_LINEAGE_CREDITS) {
    choices.push(MAX_LINEAGE_CREDITS);
  }
  return choices;
}

export interface ExtendPlan {
  isOutOfTime: boolean;
  currentCap: number;
  lineageSpent: number;
  choices: number[];
  canAddCredits: boolean;
  requiresCredits: boolean;
  requiresMinutes: boolean;
  minuteChoices: number[];
  defaultBudget: number;
  defaultExtraMinutes: number;
}

export function buildExtendPlan(fix: PausedEpochLike): ExtendPlan | null {
  if (!isPausedEpoch(fix.state) || !fix.continuable) return null;
  const isOutOfTime = fix.state === "out_of_time";
  const currentCap = currentBudgetCap(fix);
  const lineageSpent = Number(
    fix.lineage_spent_credits ?? fix.spent_credits ?? 0,
  );
  const choices = budgetChoices(currentCap);
  const canAddCredits = choices.length > 0;
  if (!isOutOfTime && !canAddCredits) return null;
  return {
    isOutOfTime,
    currentCap,
    lineageSpent,
    choices,
    canAddCredits,
    requiresCredits: !isOutOfTime,
    requiresMinutes: isOutOfTime,
    minuteChoices: EXTRA_MINUTE_PRESETS,
    defaultBudget: isOutOfTime ? 0 : (choices[0] ?? 0),
    defaultExtraMinutes: isOutOfTime ? DEFAULT_EXTRA_MINUTES : 0,
  };
}

export function resolveContinuePayload({
  plan,
  selectedBudget,
  selectedMinutes,
  notifyMe,
}: {
  plan: ExtendPlan;
  selectedBudget: number;
  selectedMinutes: number;
  notifyMe?: boolean;
}): { budgetCredits?: number; extraMinutes?: number; notifyMe: boolean } | null {
  const budgetCredits =
    selectedBudget > 0 && plan.choices.includes(selectedBudget)
      ? selectedBudget
      : plan.requiresCredits
        ? plan.choices[0]
        : undefined;
  const extraMinutes =
    selectedMinutes > 0 && plan.minuteChoices.includes(selectedMinutes)
      ? selectedMinutes
      : plan.requiresMinutes
        ? plan.defaultExtraMinutes
        : undefined;
  if (budgetCredits == null && extraMinutes == null) return null;
  if (plan.requiresCredits && budgetCredits == null) return null;
  if (plan.requiresMinutes && (extraMinutes == null || extraMinutes <= 0)) {
    return null;
  }
  return {
    ...(budgetCredits != null ? { budgetCredits } : {}),
    ...(extraMinutes != null ? { extraMinutes } : {}),
    notifyMe: Boolean(notifyMe),
  };
}

export function resolveSelections(
  plan: ExtendPlan,
  selectedBudget: number,
  selectedMinutes: number,
): { effectiveBudget: number; effectiveMinutes: number } {
  const effectiveBudget =
    selectedBudget === 0 && !plan.requiresCredits
      ? 0
      : plan.choices.includes(selectedBudget)
        ? selectedBudget
        : plan.defaultBudget;
  const effectiveMinutes =
    selectedMinutes === 0 && !plan.requiresMinutes
      ? 0
      : plan.minuteChoices.includes(selectedMinutes)
        ? selectedMinutes
        : plan.defaultExtraMinutes;
  return { effectiveBudget, effectiveMinutes };
}
