import { describe, expect, it } from "vitest";

import { paths } from "src/routes/paths";

import { blockerAction, blockerHint } from "../epochBlockers";

describe("epochBlockers quota and rate-limit mappings", () => {
  it("maps monthly quota and spend cap blockers to See usage", () => {
    expect(blockerAction("fix_org_monthly_quota_exceeded", "env-1")).toEqual({
      label: "See usage",
      href: paths.dashboard.settings.usageSummary,
    });
    expect(blockerAction("fix_org_spend_cap_exceeded", "env-1")).toEqual({
      label: "See usage",
      href: paths.dashboard.settings.usageSummary,
    });
  });

  it("maps queue limit exceeded to Open epochs", () => {
    expect(blockerAction("fix_org_queue_limit_exceeded", "env-1")).toEqual({
      label: "Open epochs",
      href: paths.dashboard.simulate.epochs,
    });
  });

  it("maps start rate limited to a retry hint", () => {
    expect(blockerHint("fix_start_rate_limited")).toBe(
      "Wait a few minutes and try again.",
    );
    expect(blockerAction("fix_start_rate_limited", "env-1")).toBeNull();
  });
});
