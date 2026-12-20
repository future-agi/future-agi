import {
  formatCreditLimit,
  parseCreditLimitInput,
  parseCredits,
} from "src/api/simulate-environments/runCost";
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

export function validateRunMaxCredits(
  raw: string,
  cost: HarnessRunCostEstimateApi | null | undefined,
  voice?: boolean,
): RunMaxCreditsValidation {
  if (!cost || cost.reason === "billing_off") {
    return { value: null, error: null };
  }
  const maxAllowed = parseCredits(cost.max_allowed);
  const typed = parseCreditLimitInput(raw);
  if (!raw.trim()) {
    if (cost.reason === "no_price" && maxAllowed != null) {
      return {
        value: null,
        error: `No price is set for ${noPriceLabel(voice)}. A workspace per-run limit cannot be enforced until an admin sets a rate.`,
      };
    }
    return { value: null, error: null };
  }
  if (typed.error || typed.value == null) {
    return { value: null, error: typed.error };
  }
  const parsed = typed.value;
  if (maxAllowed != null && parsed > maxAllowed) {
    return {
      value: parsed,
      error: `Cannot exceed the workspace maximum of ${formatCreditLimit(maxAllowed)} credits per run.`,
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
