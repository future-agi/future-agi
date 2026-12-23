import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import PoliciesTab from "./PoliciesTab";

vi.mock("./hooks/useGuardrailPolicies", () => ({
  useGuardrailPolicies: () => ({
    data: [
      {
        id: "p-enforce",
        name: "Prod enforce policy",
        scope: "key",
        mode: "enforce",
        is_active: true,
        applied_keys: ["k1"],
        updated_at: "2026-10-01T00:00:00Z",
      },
      {
        id: "p-monitor",
        name: "Staging monitor policy",
        scope: "key",
        mode: "monitor",
        is_active: true,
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

describe("PoliciesTab route enforceability indicator", () => {
  it("says the pass-through limit once, in the dialog, not on every row", () => {
    render(<PoliciesTab gatewayId="gateway" />);
    expect(
      screen.queryByText("Not enforceable on pass-through routes"),
    ).not.toBeInTheDocument();
  });
});
