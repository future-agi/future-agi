import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import PoliciesTab from "./PoliciesTab";

let mockOrgLevel = 8;
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: mockOrgLevel }),
}));
vi.mock("./hooks/useGuardrailPolicies", () => ({
  useGuardrailPolicies: () => ({
    data: [
      {
        id: "hidden",
        name: "__ui_guardrails__",
        scope: "global",
        mode: "enforce",
        is_active: true,
      },
      {
        id: "p1",
        name: "Staging policy",
        scope: "key",
        mode: "monitor",
        is_active: true,
        applied_keys: ["one", "two"],
        updated_at: "2026-10-01T00:00:00Z",
      },
      {
        id: "p2",
        name: "Everywhere",
        scope: "global",
        mode: "enforce",
        is_active: false,
        applied_keys: [],
      },
    ],
    isLoading: false,
    isError: false,
  }),
  useUpdateGuardrailPolicy: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useDeleteGuardrailPolicy: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock("./PolicyDialog", () => ({
  default: ({ open, policy, readOnly }) =>
    open ? (
      <div role="dialog">
        {policy?.name} {readOnly ? "read-only" : "editable"}
      </div>
    ) : null,
}));
vi.mock("./hooks/useGuardrailsOff", () => ({ useGuardrailsOff: () => false }));

describe("PoliciesTab", () => {
  it("hides reserved policies and shows mode and key count", () => {
    render(<PoliciesTab gatewayId="gateway" />);
    expect(screen.queryByText("__ui_guardrails__")).not.toBeInTheDocument();
    expect(screen.getByText("Staging policy")).toBeInTheDocument();
    expect(screen.getByText("2")).toBeInTheDocument();
    expect(screen.getByText("Monitor")).toBeInTheDocument();
  });

  it.each([
    [8, false],
    [3, false],
    [1, true],
  ])("level %i sees write controls disabled: %s", async (level, disabled) => {
    mockOrgLevel = level;
    render(<PoliciesTab gatewayId="gateway" />);
    const controls = [
      screen.getByRole("button", { name: "New policy" }),
      screen.getByRole("checkbox", { name: "Active Staging policy" }),
    ];
    controls.forEach((control) =>
      disabled ? expect(control).toBeDisabled() : expect(control).toBeEnabled(),
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Actions for Staging policy" }),
    );
    const remove = screen.getByRole("menuitem", { name: "Delete" });
    if (disabled) expect(remove).toHaveAttribute("aria-disabled", "true");
    else expect(remove).not.toHaveAttribute("aria-disabled");
  });

  it.each([
    [8, "Edit", "editable"],
    [3, "Edit", "editable"],
    [1, "View", "read-only"],
  ])("level %i can open a policy: %s, %s", async (level, label, access) => {
    mockOrgLevel = level;
    render(<PoliciesTab gatewayId="gateway" />);
    await userEvent.click(
      screen.getByRole("button", { name: "Actions for Staging policy" }),
    );
    expect(screen.getAllByRole("menuitem")).toHaveLength(2);
    const item = screen.getByRole("menuitem", { name: label });
    expect(item).not.toHaveAttribute("aria-disabled");
    await userEvent.click(item);
    expect(await screen.findByText(`Staging policy ${access}`)).toBeVisible();
  });
});
