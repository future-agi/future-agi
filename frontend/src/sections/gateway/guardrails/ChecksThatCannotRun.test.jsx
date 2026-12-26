import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ChecksThatCannotRun from "./ChecksThatCannotRun";
import PoliciesTab from "./PoliciesTab";

const REASON =
  "Check 'input-validation': deny_patterns[0] cannot run: pattern has an unterminated group";
const policy = (name, more) => ({
  id: name,
  name,
  scope: "key",
  mode: "enforce",
  is_active: true,
  applied_keys: ["k1"],
  updated_at: "2026-10-01T00:00:00Z",
  guardrail_unrunnable_checks: [],
  ...more,
});

vi.mock("./hooks/useGuardrailPolicies", () => ({
  useGuardrailPolicies: () => ({
    data: [
      policy("Prod", { guardrail_unrunnable_checks: [REASON] }),
      policy("Off", {
        guardrail_unrunnable_checks: [REASON],
        is_active: false,
      }),
      policy("Good"),
      policy("Older answer", { guardrail_unrunnable_checks: undefined }),
    ],
    isLoading: false,
    isError: false,
  }),
  useUpdateGuardrailPolicy: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useDeleteGuardrailPolicy: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock("./PolicyDialog", () => ({ default: () => null }));

describe("checks that cannot run", () => {
  it("names what cannot run, and that it stops nothing", () => {
    render(<ChecksThatCannotRun reasons={[REASON]} />);
    const note = screen.getByRole("alert");
    expect(note).toHaveTextContent("this stops nothing");
    expect(note).toHaveTextContent(REASON);
  });

  it("shows nothing when every check runs", () => {
    render(<ChecksThatCannotRun />);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("names the policy, and only the ones that are on", () => {
    render(<PoliciesTab gatewayId="gateway" />);
    const said = screen.getAllByRole("listitem").map((li) => li.textContent);
    expect(said).toEqual([`Prod: ${REASON}`]);
  });
});
