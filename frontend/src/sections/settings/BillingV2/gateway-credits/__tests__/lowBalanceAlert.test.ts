import { describe, expect, it } from "vitest";

import { lowBalanceStatus } from "../lowBalanceAlert";

const BASE = {
  low_balance_threshold_usd: null,
  low_balance_default_usd: "10.00",
  low_balance_alert_enabled: true,
  auto_reload: { enabled: false },
};

describe("lowBalanceStatus", () => {
  it.each([
    ["the default", {}, "Low-balance alert below $10.00 (default)"],
    [
      "an own level",
      { low_balance_threshold_usd: "7.00" },
      "Low-balance alert below $7.00",
    ],
    ["off", { low_balance_alert_enabled: false }, "Low-balance alert off"],
    [
      "no credit yet",
      { low_balance_default_usd: null },
      "Low-balance alert starts with your first credit",
    ],
    [
      "a running auto-reload",
      { auto_reload: { enabled: true } },
      "Low-balance alert only if auto-reload does not come in time",
    ],
    [
      "a saved auto-reload that this release does not run",
      {
        auto_reload: {
          enabled: true,
          disabled_reason: "auto_reload_unavailable",
        },
      },
      "Low-balance alert below $10.00 (default)",
    ],
    [
      "auto-reload without a current agreement",
      {
        auto_reload: {
          enabled: true,
          disabled_reason: "auto_reload_consent_required",
        },
      },
      "Low-balance alert below $10.00 (default)",
    ],
  ])("states %s", (_case, change, text) => {
    expect(lowBalanceStatus({ ...BASE, ...change })).toBe(text);
  });
});
