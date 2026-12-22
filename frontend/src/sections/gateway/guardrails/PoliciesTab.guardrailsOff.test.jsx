import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import PoliciesTab from "./PoliciesTab";

const guardrailsOffMock = vi.fn(() => false);

vi.mock("./hooks/useGuardrailsOff", () => ({
  useGuardrailsOff: (...args) => guardrailsOffMock(...args),
}));

vi.mock("./hooks/useGuardrailPolicies", () => ({
  useGuardrailPolicies: () => ({
    data: [
      {
        id: "active-policy",
        name: "Key enforce policy",
        scope: "key",
        mode: "enforce",
        is_active: true,
        runs_on_gateway: false,
        applied_keys: ["k1"],
        updated_at: "2026-10-01T00:00:00Z",
      },
      {
        id: "inactive-policy",
        name: "Key paused policy",
        scope: "key",
        mode: "monitor",
        is_active: false,
        runs_on_gateway: false,
        applied_keys: ["k2"],
        updated_at: "2026-10-01T00:00:00Z",
      },
    ],
    isLoading: false,
    isError: false,
  }),
  useUpdateGuardrailPolicy: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useDeleteGuardrailPolicy: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock("./PolicyDialog", () => ({ default: () => null }));

describe("PoliciesTab when gateway guardrail pipeline is disabled", () => {
  beforeEach(() => {
    guardrailsOffMock.mockReset();
  });

  it("shows Not enforced and saved-active labels while guardrails are off", () => {
    guardrailsOffMock.mockReturnValue(true);
    render(<PoliciesTab gatewayId="gw-1" />);

    expect(guardrailsOffMock).toHaveBeenCalledWith("gw-1");
    expect(screen.getByText("Status")).toBeInTheDocument();
    expect(screen.queryByText("Active")).not.toBeInTheDocument();

    const activeRow = screen.getByTestId("guardrail-policy-row-active-policy");
    expect(
      within(activeRow).getByTestId(
        "guardrail-policy-not-enforced-active-policy",
      ),
    ).toHaveTextContent("Not enforced");
    expect(
      within(activeRow).queryByTestId("guardrail-policy-dormant-active-policy"),
    ).not.toBeInTheDocument();
    expect(
      within(activeRow).getByLabelText("Saved active Key enforce policy"),
    ).toBeInTheDocument();

    const inactiveRow = screen.getByTestId(
      "guardrail-policy-row-inactive-policy",
    );
    expect(
      within(inactiveRow).queryByTestId(
        "guardrail-policy-not-enforced-inactive-policy",
      ),
    ).not.toBeInTheDocument();
    expect(
      within(inactiveRow).getByLabelText("Saved active Key paused policy"),
    ).toBeInTheDocument();
  });

  it("preserves Active column and dormant badge when guardrails are enabled", () => {
    guardrailsOffMock.mockReturnValue(false);
    render(<PoliciesTab gatewayId="gw-1" />);

    expect(screen.getByText("Active")).toBeInTheDocument();
    const activeRow = screen.getByTestId("guardrail-policy-row-active-policy");
    expect(
      within(activeRow).queryByTestId(
        "guardrail-policy-not-enforced-active-policy",
      ),
    ).not.toBeInTheDocument();
    expect(
      within(activeRow).getByTestId("guardrail-policy-dormant-active-policy"),
    ).toBeInTheDocument();
    expect(
      within(activeRow).getByLabelText("Active Key enforce policy"),
    ).toBeInTheDocument();
  });
});
