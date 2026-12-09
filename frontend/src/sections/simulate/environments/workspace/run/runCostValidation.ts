import { MAX_RUN_CREDITS } from "src/api/simulate-environments/runCost";
import type { HarnessRunCostEstimateApi } from "src/generated/api-contracts/api.schemas";

export interface RunMaxCreditsValidation {
  value: number | null;
  error: string | null;
}

function noPriceLabel(voice?: boolean): string {
  if (voice === true) return "voice simulation";
  if (voice === false) return "text simulation";
  return "this simulation";
}

export function unavailableCostReasonText(
  reason: HarnessRunCostEstimateApi["reason"],
  voice?: boolean,
): string | null {
  if (reason === "no_history") {
    return "Can't estimate · no earlier metered run of this environment";
  }
  if (reason === "no_price") {
    return `Can't estimate · no price set for ${noPriceLabel(voice)}`;
  }
  return null;
}

export function validateRunMaxCredits(
  raw: string,
  cost: HarnessRunCostEstimateApi | null | undefined,
  voice?: boolean,
): RunMaxCreditsValidation {
  if (!cost || cost.reason === "billing_off") {
    return { value: null, error: null };
  }
  const trimmed = raw.trim();
  if (!trimmed) {
    if (cost.reason === "no_price" && cost.max_allowed != null) {
      return {
        value: null,
        error: `No price is set for ${noPriceLabel(voice)}. A workspace per-run limit cannot be enforced until an admin sets a rate.`,
      };
    }
    return { value: null, error: null };
  }
  if (!/^\d+$/.test(trimmed)) {
    return {
      value: null,
      error: "Enter a whole number of credits (1 or more).",
    };
  }
  const parsed = Number(trimmed);
  if (!Number.isSafeInteger(parsed) || parsed < 1 || parsed > MAX_RUN_CREDITS) {
    return {
      value: null,
      error: "Enter a whole number of credits (1 or more).",
    };
  }
  if (cost.max_allowed != null && parsed > cost.max_allowed) {
    return {
      value: parsed,
      error: `Cannot exceed the workspace maximum of ${cost.max_allowed.toLocaleString("en-US")} credits per run.`,
    };
  }
  if (cost.reason === "no_price") {
    return {
      value: parsed,
      error: `No price is set for ${noPriceLabel(voice)}. Clear the limit to run without one, or ask an admin to set a rate.`,
    };
  }
  return { value: parsed, error: null };
}
