import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import SetBudgetDialog from "./SetBudgetDialog";

vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useSetBudget: () => ({ mutate: vi.fn(), isPending: false }),
}));

const open = (props = {}) =>
  render(
    <SetBudgetDialog
      open
      onClose={props.onClose || vi.fn()}
      gatewayId="default"
      budgetEditorHref="/dashboard/gateway/settings?tab=org-config"
      {...props}
    />,
  );

describe("Set budget dialog (g24d)", () => {
  it("uses sentence case", () => {
    open();
    expect(screen.getByText("Set budget")).toBeInTheDocument();
    expect(screen.getByLabelText(/Budget level(?!s)/)).toBeInTheDocument();
    expect(screen.getByLabelText(/Alert threshold \(%\)/)).toBeInTheDocument();
    expect(screen.getByLabelText("When limit is exceeded")).toBeInTheDocument();
    expect(screen.queryByText("Budget Level")).toBeNull();
    expect(screen.queryByText("When Limit Exceeded")).toBeNull();
  });

  it("has an X that closes", async () => {
    const onClose = vi.fn();
    open({ onClose });
    await userEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalled();
  });

  it("limit placeholder does not read like a value", () => {
    open();
    expect(screen.getByLabelText(/Limit \(\$\)/)).toHaveAttribute(
      "placeholder",
      expect.stringMatching(/^e\.g\./),
    );
  });

  it("says why Save is disabled", () => {
    open();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(screen.getByTestId("save-disabled-reason")).toHaveTextContent(
      /Choose a budget level/,
    );
  });

  it("Change period is a link in the limit helper text, not a loose button", () => {
    open();
    const link = screen.getByRole("link", { name: "Change period" });
    expect(link.className).not.toMatch(/MuiButton/);
    expect(link.closest(".MuiFormHelperText-root")).not.toBeNull();
  });
});
