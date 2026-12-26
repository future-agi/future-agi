import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import GuardrailNotes from "./GuardrailNotes";
import PoliciesTab from "./PoliciesTab";

const NOTE =
  "One part of check 'input-validation' is passed over, the rest works: deny_patterns[0] cannot run: pattern has an unterminated group.";
const policy = (name, more) => ({
  id: name,
  name,
  scope: "key",
  mode: "enforce",
  is_active: true,
  applied_keys: ["k1"],
  updated_at: "2026-10-01T00:00:00Z",
  guardrail_notes: [],
  ...more,
});

vi.mock("./hooks/useGuardrailPolicies", () => ({
  useGuardrailPolicies: () => ({
    data: [
      policy("Prod", { guardrail_notes: [NOTE] }),
      policy("Off", { guardrail_notes: [NOTE], is_active: false }),
      policy("Good"),
      policy("Older answer", { guardrail_notes: undefined }),
    ],
    isLoading: false,
    isError: false,
  }),
  useUpdateGuardrailPolicy: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useDeleteGuardrailPolicy: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock("./PolicyDialog", () => ({ default: () => null }));

describe("notes about saved checks", () => {
  it("shows what the server says, and advises nothing of its own", () => {
    render(<GuardrailNotes notes={[NOTE]} />);
    const note = screen.getByRole("alert");
    expect(note.textContent).toBe(`A mistake in a saved check${NOTE}`);
  });

  it("shows nothing when no check has a mistake", () => {
    render(<GuardrailNotes />);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("names the policy, and only the ones that are on", () => {
    render(<PoliciesTab gatewayId="gateway" />);
    const said = screen.getAllByRole("listitem").map((li) => li.textContent);
    expect(said).toEqual([`Prod: ${NOTE}`]);
  });
});
