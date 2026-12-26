import { describe, it, expect, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ConfirmDowngrade from "../ConfirmDowngrade";

const PREVIEW = {
  target_plan_display_name: "Developer",
  estimated_charge_today_usd: 0,
  recurring_usd: 0,
  effective_date: "2027-01-01",
  lost_features: ["SSO"],
};

function renderDialog(preview) {
  render(
    <ConfirmDowngrade
      open
      onClose={vi.fn()}
      onConfirm={vi.fn()}
      preview={preview}
    />,
  );
}

describe("ConfirmDowngrade dates", () => {
  it("names no next charge when the plan ends without a renewal", () => {
    renderDialog(PREVIEW);

    expect(screen.queryByText("Next charge date")).not.toBeInTheDocument();
    expect(
      screen.getByText("Changes effective 2027-01-01:"),
    ).toBeInTheDocument();
  });

  it("shows the renewal date, not the date the change takes effect", () => {
    renderDialog({
      ...PREVIEW,
      next_renewal_date: "2027-02-01",
      recurring_usd: 29,
    });

    expect(screen.getByText("Next charge date")).toBeInTheDocument();
    expect(screen.getByText(/^2027-02-01 \(/)).toBeInTheDocument();
  });
});
