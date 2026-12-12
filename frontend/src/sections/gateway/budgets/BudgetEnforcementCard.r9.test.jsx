import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "src/utils/test-utils";
import BudgetEnforcementCard from "./BudgetEnforcementCard";

// Admission caps on the Budgets page at 390: the caps block stays short (a
// one-line summary and a Show caps disclosure) so a budget level below it is
// on the first screen; at 1440 every cap shows as before.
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

const original = window.matchMedia;
function setNarrow(narrow) {
  window.matchMedia = vi.fn((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
}
afterEach(() => {
  window.matchMedia = original;
});

const BUDGETS = {
  enabled: true,
  admission_caps_enabled: true,
  policy_revision: 2,
  agents: {
    "agent-checkout": { limit: 25, activated_at: "2026-11-24T00:00:00Z" },
  },
  key_ids: { [KEY_ID]: { limit: 10 } },
};

const renderCard = () =>
  render(
    <BudgetEnforcementCard
      gatewayId="default"
      budgets={BUDGETS}
      sectionsEnforced={["budgets"]}
    />,
  );

describe("admission caps block at 390", () => {
  it("shows a one-line summary with the caps behind Show caps", () => {
    setNarrow(true);
    renderCard();
    const caps = screen.getByLabelText("Admission caps");
    expect(within(caps).getByTestId("budget-caps-summary")).toHaveTextContent(
      "Daily caps are on: 1 agent cap, 1 key cap.",
    );
    const toggle = within(caps).getByRole("button", { name: "Show caps" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    // The long copy and the cap lines wait behind the disclosure.
    expect(screen.queryByTestId("budget-caps-on-notice")).toBeNull();
    expect(screen.queryByTestId("budget-unbound-key-note")).toBeNull();
    expect(caps.textContent).not.toMatch(/\$25\.00 daily/);
  });

  it("opens the caps and closes them again", async () => {
    setNarrow(true);
    const user = userEvent.setup();
    renderCard();
    const caps = screen.getByLabelText("Admission caps");
    await user.click(within(caps).getByRole("button", { name: "Show caps" }));
    const toggle = within(caps).getByRole("button", { name: "Hide caps" });
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("budget-caps-on-notice")).toBeInTheDocument();
    expect(caps.textContent).toMatch(/Agent agent-checkout: \$25\.00 daily/);
    expect(caps.textContent).toMatch(/Key prod-key: \$10\.00 daily/);
    expect(screen.getByTestId("budget-unbound-key-note")).toBeInTheDocument();
    await user.click(toggle);
    expect(screen.queryByTestId("budget-caps-on-notice")).toBeNull();
  });
});

describe("admission caps block at 1440", () => {
  it("shows every cap without a disclosure", () => {
    setNarrow(false);
    renderCard();
    const caps = screen.getByLabelText("Admission caps");
    expect(within(caps).queryByRole("button", { name: /caps$/ })).toBeNull();
    expect(screen.getByTestId("budget-caps-on-notice")).toBeInTheDocument();
    expect(caps.textContent).toMatch(/Agent agent-checkout: \$25\.00 daily/);
  });
});
