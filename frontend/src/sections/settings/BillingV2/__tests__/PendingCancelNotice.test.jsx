import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";

import PendingCancelNotice from "../PendingCancelNotice";

const TEAM = {
  plan: "team",
  plan_display_name: "Team",
  is_pricing_v2: true,
  is_v2_subscription: true,
  pending_cancel: true,
  cancel_at: "2027-01-01T00:00:00+00:00",
};

describe("PendingCancelNotice", () => {
  it.each([
    [
      "the plan, its last day and what follows",
      TEAM,
      "Your Team plan stays active until Jan 1, 2027 and does not renew. You then move to Developer.",
    ],
    [
      "no day when the server sends none",
      { ...TEAM, cancel_at: null },
      "Your Team plan stays active until the end of the paid period and does not renew. You then move to Developer.",
    ],
    [
      "an add-on of the older plans",
      {
        plan: "boost",
        plan_display_name: "Boost",
        pending_cancel: true,
        cancel_at: "2027-01-01T00:00:00+00:00",
      },
      "Your Boost add-on stays active until Jan 1, 2027 and does not renew.",
    ],
    [
      "a contract as a plan",
      {
        plan: "enterprise",
        is_pricing_v2: true,
        pending_cancel: true,
        cancel_at: null,
      },
      "Your plan stays active until the end of the paid period and does not renew.",
    ],
  ])("names %s", (_label, overview, sentence) => {
    render(<PendingCancelNotice overview={overview} />);
    expect(screen.getByRole("alert")).toHaveTextContent(sentence);
  });

  it.each([[undefined], [{ ...TEAM, pending_cancel: false }]])(
    "shows nothing without a scheduled cancellation",
    (overview) => {
      render(<PendingCancelNotice overview={overview} />);
      expect(screen.queryByRole("alert")).toBeNull();
    },
  );
});
