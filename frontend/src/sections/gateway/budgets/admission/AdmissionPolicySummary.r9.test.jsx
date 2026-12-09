import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import AdmissionPolicySummary from "./AdmissionPolicySummary";

// The Organization admission policy panel, loaded: an agent cap reads by its
// agent name (the same name the Budgets page shows), amounts read in dollars,
// and the policy's notes sit in one notice.
const originalMatchMedia = window.matchMedia;

function setPhone(phone) {
  window.matchMedia = vi.fn((query) => ({
    matches: phone && /max-width:\s*639/.test(query),
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
  }));
}

afterEach(() => {
  window.matchMedia = originalMatchMedia;
});

const CONFIG = {
  organization: "org-a",
  version: 3,
  budgets: {
    enabled: true,
    admission_caps_enabled: true,
    policy_revision: 4,
    agents: {
      "agent-checkout": { limit: 25, activated_at: "2026-11-24T00:00:00Z" },
    },
    key_ids: { gk_prod_7f3a: { limit: 10 } },
  },
  routing: { agents: { max_run_usd: 3 } },
};

const BOUND = {
  ...CONFIG,
  routing: {
    agents: { key_bindings: { gk_prod_7f3a: "agent-checkout" } },
  },
};

describe.each([
  ["1440", false],
  ["390", true],
])("admission policy panel loaded at %s", (_width, phone) => {
  it("shows the agent cap by its agent name, not a numbered label", () => {
    setPhone(phone);
    render(<AdmissionPolicySummary config={CONFIG} />);
    const summary = screen.getByTestId("admission-policy-current");
    expect(summary).toHaveTextContent("agent-checkout");
    expect(summary.textContent).not.toMatch(/Agent \d/);
    // The agent name is the label, so it has no Copy reference of its own.
    expect(
      within(summary).queryByRole("button", {
        name: /Copy reference for .*agent-checkout/,
      }),
    ).toBeNull();
    // An opaque key id still sits behind Copy reference.
    expect(summary.textContent).not.toContain("gk_prod_7f3a");
  });

  it("reads the enforced threshold in dollars, without micro-dollars", () => {
    setPhone(phone);
    render(<AdmissionPolicySummary config={CONFIG} />);
    const summary = screen.getByTestId("admission-policy-current");
    expect(summary.textContent).not.toMatch(/micro-dollar/i);
    expect(
      screen.getByTestId("admission-enforced-agent-agent-checkout"),
    ).toHaveTextContent("$25");
  });

  it("names the bound agent in the key bindings", () => {
    setPhone(phone);
    render(<AdmissionPolicySummary config={BOUND} />);
    const bindings = screen.getByTestId("admission-bindings-current");
    expect(bindings).toHaveTextContent("agent-checkout");
    expect(bindings.textContent).not.toMatch(/Agent \d/);
  });

  it("shows a first-activation time the policy lacks as a dash", () => {
    setPhone(phone);
    render(<AdmissionPolicySummary config={CONFIG} />);
    const summary = screen.getByTestId("admission-policy-current");
    expect(summary.textContent).not.toMatch(/Not recorded/);
    if (phone) {
      expect(summary).toHaveTextContent("First activated: —");
    } else {
      const keyRow = within(summary)
        .getAllByRole("row")
        .find((row) => row.textContent.startsWith("Key"));
      const cells = within(keyRow).getAllByRole("cell");
      expect(cells[cells.length - 1]).toHaveTextContent(/^—$/);
    }
  });

  it("puts the policy's notes in one notice", () => {
    setPhone(phone);
    render(<AdmissionPolicySummary config={CONFIG} />);
    const summary = screen.getByTestId("admission-policy-current");
    expect(within(summary).getAllByRole("alert")).toHaveLength(1);
  });
});
