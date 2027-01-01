import {
  formatResetCountdown,
  nextUtcPeriodResetIso,
} from "../utils/resetWindow";

export function formatCompact(value) {
  const n = Number(value || 0);
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`;
  return String(n);
}

const COOLDOWN_REASONS = {
  usage_limit_reached: "Usage limit reached",
  rate_limited_429: "429 rate-limited",
  http_429: "429 rate-limited",
  provider_overloaded_529: "Overloaded (529)",
  http_529: "Overloaded (529)",
  retryable_error: "Retrying after error",
};

/** "Usage limit reached · Resets in 3h 12m"; null with no cooldown time. */
export function formatCooldown(cooldownUntil, cooldownReason) {
  const countdown = formatResetCountdown(cooldownUntil);
  if (!countdown) return null;
  if (countdown === "Resetting now") return "Recovering";
  return `${COOLDOWN_REASONS[cooldownReason] || "Cooldown"} · ${countdown}`;
}

const withReset = (text, resetsAt) => {
  const countdown = formatResetCountdown(resetsAt);
  return { text: countdown ? `${text} · ${countdown}` : text, resetsAt };
};

const pctOf = (used, cap) =>
  Math.max(0, Math.min(100, Math.round((Number(used || 0) / cap) * 100)));

/** The provider's own requests and tokens per minute, when it reports them. */
export function upstreamRateFacts(quota = {}) {
  const facts = [];
  if (quota.rpm_limit > 0) {
    facts.push({
      id: "rpm",
      ...withReset(
        `${quota.rpm_remaining ?? 0}/${quota.rpm_limit} RPM`,
        quota.rpm_reset_at,
      ),
    });
  }
  if (quota.tpm_limit > 0) {
    facts.push({
      id: "tpm",
      ...withReset(
        `${formatCompact(quota.tpm_remaining)}/${formatCompact(quota.tpm_limit)} TPM`,
        quota.tpm_reset_at,
      ),
    });
  }
  return facts;
}

/** Every countdown an account shows, as one text that changes when one does. */
export function accountCountdowns(account) {
  const quota = account?.quota || {};
  return [
    formatCooldown(quota.cooldown_until, quota.cooldown_reason),
    ...upstreamRateFacts(quota).map((fact) => fact.text),
    ...accountCapFacts(account).map((fact) => fact.text),
  ].join("|");
}

/** The caps set on the account in the console: used, cap and reset. */
export function accountCapFacts(account) {
  const quota = account?.quota || {};
  const facts = [];
  const dailyCap = Number(account?.daily_token_cap) || 0;
  if (dailyCap > 0) {
    facts.push({
      id: "daily",
      usedPct: pctOf(quota.daily_tokens_used, dailyCap),
      ...withReset(
        `${formatCompact(quota.daily_tokens_used)} / ${formatCompact(dailyCap)} tokens/day`,
        quota.daily_reset_at || nextUtcPeriodResetIso("daily"),
      ),
    });
  }
  const monthlyCap = Number(account?.monthly_usd_cap) || 0;
  if (monthlyCap > 0) {
    facts.push({
      id: "monthly",
      usedPct: pctOf(quota.monthly_usd_used, monthlyCap),
      ...withReset(
        `$${Number(quota.monthly_usd_used || 0).toFixed(2)} / $${monthlyCap.toLocaleString()}/month`,
        quota.monthly_reset_at || nextUtcPeriodResetIso("monthly"),
      ),
    });
  }
  return facts;
}
