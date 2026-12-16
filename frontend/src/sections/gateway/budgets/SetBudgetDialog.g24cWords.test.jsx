import React from "react";
import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import SetBudgetDialog from "./SetBudgetDialog";

vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useSetBudget: () => ({ mutate: vi.fn(), isPending: false }),
}));

describe("Set budget dialog (g24c words)", () => {
  it("does not print the raw warning key", () => {
    render(<SetBudgetDialog open onClose={vi.fn()} gatewayId="default" />);
    expect(document.body.textContent).not.toMatch(/org_budget_warning/);
  });

  it("shows a visible 'Choose a level' placeholder", () => {
    render(<SetBudgetDialog open onClose={vi.fn()} gatewayId="default" />);
    expect(screen.getByText("Choose a level")).toBeInTheDocument();
  });

  it.each([
    [
      "creating with a negative limit",
      null,
      "-5",
      "Enter a limit of 0 or more.",
    ],
    [
      "editing with a negative limit",
      { level: "org_limit", limit: 100 },
      "-5",
      "Enter a limit of 0 or more.",
    ],
    [
      "editing with an empty limit",
      { level: "org_limit", limit: 100 },
      "",
      "Enter a limit, or 0 for no limit.",
    ],
  ])("shows what to fix when %s", async (_, budget, value, message) => {
    const user = userEvent.setup({ pointerEventsCheck: 0 });
    render(
      <SetBudgetDialog open onClose={vi.fn()} gatewayId="gw" budget={budget} />,
    );
    if (!budget) {
      await user.click(screen.getByLabelText(/Budget level(?!s)/));
      await user.click(screen.getByRole("option", { name: "Organization" }));
    }
    const limit = screen.getByRole("spinbutton", { name: "Limit ($)" });
    fireEvent.change(limit, { target: { value } });
    expect(limit).toHaveAccessibleDescription(message);
    expect(limit).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByTestId("save-disabled-reason")).toHaveTextContent(
      message,
    );
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("explains a negative limit inline", async () => {
    const user = userEvent.setup();
    render(<SetBudgetDialog open onClose={vi.fn()} gatewayId="default" />);
    await user.type(screen.getByLabelText(/Limit \(\$\)/), "-5");
    expect(screen.getByLabelText(/Limit \(\$\)/)).toHaveAccessibleDescription(
      "Enter a limit of 0 or more.",
    );
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });
});
