import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import SetBudgetDialog from "./SetBudgetDialog";

const mockMutate = vi.fn(() => new Promise(() => {}));

vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useSetBudget: () => ({ mutateAsync: mockMutate }),
}));

// TH-15425: a new org budget blocks by default, as Org Config's Hard limit
// switch does; a stored action loads as is.
describe("SetBudgetDialog default action (TH-15425)", () => {
  beforeEach(() => {
    mockMutate.mockClear();
  });

  it.each([
    ["Organization", "org_limit"],
    ["Hard limit", "hard_limit"],
  ])(
    "saves a new %s budget as block when the action is untouched",
    async (label, level) => {
      const user = userEvent.setup({ pointerEventsCheck: 0 });
      render(<SetBudgetDialog open onClose={vi.fn()} gatewayId="gw" />);

      await user.click(screen.getByLabelText(/Budget level(?!s)/));
      await user.click(screen.getByRole("option", { name: label }));
      await user.type(screen.getByLabelText(/Limit \(\$\)/), "250");
      await user.click(screen.getByRole("button", { name: "Save" }));

      expect(mockMutate.mock.calls[0][0]).toMatchObject({
        level,
        config: { limit: 250, on_exceed: "block" },
      });
    },
  );

  it("keeps an existing warn budget as warn when edited", async () => {
    const user = userEvent.setup({ pointerEventsCheck: 0 });
    render(
      <SetBudgetDialog
        open
        onClose={vi.fn()}
        gatewayId="gw"
        budget={{ level: "org_limit", limit: 100, on_exceed: "warn" }}
      />,
    );
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(mockMutate.mock.calls[0][0].config).toMatchObject({
      limit: 100,
      on_exceed: "warn",
    });
  });
});
