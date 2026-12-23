// The low-balance email's three settings (managed-credits/settings/): the
// default level, 20% of the last top-up or grant, which the server works out;
// the organization's own level; and off.
import { formatAmount } from "./format";

export type LowBalanceChoice = "default" | "own" | "off";

type Usd = number | string | null | undefined;

export interface LowBalanceSummary {
  low_balance_threshold_usd?: Usd;
  low_balance_default_usd?: Usd;
  low_balance_alert_enabled?: boolean;
  auto_reload?: { enabled?: boolean; disabled_reason?: string } | null;
}

const isSet = (value: Usd) =>
  value !== null && value !== undefined && value !== "";

export const DEFAULT_LEVEL_TEXT =
  "20% of your last top-up, or of your last credit grant if you never topped up. The level changes with your next top-up.";
export const DEFAULT_PAUSED_TEXT =
  "With auto-reload on, this email is sent only if the reload doesn't come in time.";
export const LEVEL_REQUIRED_ERROR =
  "Enter your own alert level, or choose another option.";

export function lowBalanceChoice(summary: LowBalanceSummary): LowBalanceChoice {
  if (summary.low_balance_alert_enabled === false) return "off";
  return isSet(summary.low_balance_threshold_usd) ? "own" : "default";
}

export function defaultLevelLabel(summary: LowBalanceSummary): string {
  return isSet(summary.low_balance_default_usd)
    ? `Default: below ${formatAmount(summary.low_balance_default_usd)}`
    : "Default: starts with your first credit";
}

/** One line for the Billing page: what the saved setting does. */
export function lowBalanceStatus(summary: LowBalanceSummary): string {
  const choice = lowBalanceChoice(summary);
  if (choice === "off") return "Low-balance alert off";
  if (choice === "own") {
    return `Low-balance alert below ${formatAmount(summary.low_balance_threshold_usd)}`;
  }
  // A reason (no current consent, not in this build) means it is not running.
  if (
    summary.auto_reload?.enabled === true &&
    !summary.auto_reload.disabled_reason
  ) {
    return "Low-balance alert only if auto-reload does not come in time";
  }
  return isSet(summary.low_balance_default_usd)
    ? `Low-balance alert below ${formatAmount(summary.low_balance_default_usd)} (default)`
    : "Low-balance alert starts with your first credit";
}
