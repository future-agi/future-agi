import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import SetBudgetDialog from "./SetBudgetDialog";
import { ORG_LEVEL_LABELS } from "./budgetLevels";

vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useSetBudget: () => ({ mutate: vi.fn(), isPending: false }),
}));

const open = () =>
  render(
    <SetBudgetDialog
      open
      onClose={vi.fn()}
      gatewayId="default"
      budgetEditorHref="/dashboard/gateway/settings?tab=org-config"
    />,
  );

describe("Set budget dialog (R5)", () => {
  it("the level reads Hard limit in the select and in the shared labels", async () => {
    expect(ORG_LEVEL_LABELS.hard_limit).toBe("Hard limit");
    open();
    await userEvent.click(screen.getByLabelText(/Budget level(?!s)/));
    expect(
      screen.getByRole("option", { name: "Hard limit" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "Hard Limit" })).toBeNull();
  });

  it("Change period is a link in the limit helper text and opens in a new tab", () => {
    open();
    const dialog = screen.getByRole("dialog");
    expect(
      within(dialog).queryByRole("button", { name: "Change period" }),
    ).toBeNull();
    const link = within(dialog).getByRole("link", { name: "Change period" });
    expect(link.closest(".MuiFormHelperText-root")).not.toBeNull();
    expect(link).toHaveAttribute("target", "_blank");
  });
});
