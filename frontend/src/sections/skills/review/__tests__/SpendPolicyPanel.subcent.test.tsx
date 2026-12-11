import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import SpendPolicyPanel from "../SpendPolicyPanel";

describe("SpendPolicyPanel — sub-cent allowance summary", () => {
  it("keeps sub-cent allowance figures consistent between the summary line and the input", () => {
    render(
      <SpendPolicyPanel
        scopeKey="scope"
        state="ready"
        policy={{
          revision: 3,
          enabled: true,
          startsAt: "2026-11-01T00:00:00Z",
          endsAt: "2026-12-01T00:00:00Z",
          periodLimitUsd: "0.00500000",
          knownEstimateUsd: "0.00000000",
          committedUsd: "0.00000000",
          remainingUsd: "0.00500000",
          unknownReservedUsd: "0.00000000",
          priorPeriodUnknownUsd: "0.00000000",
        }}
        canManage
        onSave={vi.fn()}
      />,
    );

    expect(
      screen.getByText(/\$0\.005 limit · \$0\.00 used · \$0\.005 left/),
    ).toBeVisible();
    expect(
      screen.getByRole("textbox", { name: "Monthly allowance (USD)" }),
    ).toHaveValue("0.005");
  });
});
