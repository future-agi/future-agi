import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import BudgetEnforcementCard from "./BudgetEnforcementCard";

// Admission caps on the Budgets page: one callout in the card, and every cap
// says which agent or key it caps.
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useUpdateConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
const KEY_ID = "5f0c2a9e-1b7d-4c3e-9a51-0d6f7e8a9b10";
vi.mock("../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({
    data: [{ gatewayKeyId: KEY_ID, name: "prod-key" }],
  }),
}));

const BUDGETS = {
  enabled: true,
  admission_caps_enabled: true,
  policy_revision: 2,
  agents: {
    "agent-checkout": { limit: 25, activated_at: "2026-11-24T00:00:00Z" },
  },
  key_ids: { [KEY_ID]: { limit: 10 } },
};

const renderCard = (sectionsEnforced = []) =>
  render(
    <BudgetEnforcementCard
      gatewayId="default"
      budgets={BUDGETS}
      sectionsEnforced={sectionsEnforced}
    />,
  );

describe("admission caps on the Budgets page", () => {
  it("shows one callout, not one per notice", () => {
    renderCard([]);
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    expect(screen.getByRole("alert")).toHaveTextContent(
      /Not enforced on this gateway/,
    );
    // The caps notice and the switch reason are still said, as plain text.
    expect(screen.getByTestId("budget-caps-on-notice")).toHaveTextContent(
      /Daily caps are on/,
    );
    expect(
      screen.getByText(/deactivate daily admission caps/i),
    ).toBeInTheDocument();
  });

  it("names every cap by its agent or key", () => {
    renderCard(["budgets"]);
    const caps = screen.getByLabelText("Admission caps");
    expect(caps.textContent).not.toMatch(/cap \d/i);
    expect(caps.textContent).toMatch(/Agent agent-checkout: \$25\.00 daily/);
    expect(caps.textContent).toMatch(/Key prod-key: \$10\.00 daily/);
    // The key's raw id stays behind Copy reference.
    expect(caps.textContent).not.toContain(KEY_ID);
    expect(
      within(caps).getByRole("button", {
        name: "Copy reference for Key prod-key",
      }),
    ).toBeInTheDocument();
  });
});
