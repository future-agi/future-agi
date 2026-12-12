import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import AdmissionPolicySummary from "./AdmissionPolicySummary";

const originalMatchMedia = window.matchMedia;
function setPhone() {
  window.matchMedia = vi.fn((query) => ({
    matches: /max-width:\s*639/.test(query),
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
  }));
}

const KEY_ID = "gk_prod_7f3a";
const cap = (limit) => ({
  limit,
  period: "daily",
  activated_at: "2026-11-24T00:00:00Z",
});
const LOADED = {
  organization: "org-a",
  version: 2,
  budgets: {
    enabled: true,
    admission_caps_enabled: true,
    policy_revision: 0,
    agents: { "agent-checkout": cap(25) },
    key_ids: { [KEY_ID]: cap(10) },
  },
};

function cardTitles() {
  return within(screen.getByTestId("stacked-row-cards"))
    .getAllByTestId("stacked-row-card")
    .map((card) => card.textContent);
}

beforeEach(() => setPhone());
afterEach(() => {
  window.matchMedia = originalMatchMedia;
});

describe("organization admission panel, loaded at 390, key card title", () => {
  it("reads 'API key' once for a key with no known name", () => {
    render(<AdmissionPolicySummary config={LOADED} />);
    const keyCard = cardTitles().find((text) => text.includes("$10"));
    expect(keyCard).toMatch(/^API key/);
    expect(keyCard).not.toMatch(/Key · API key/);
    expect(keyCard).not.toContain(KEY_ID);
  });

  it("puts the key name after the scope when the key list names it", () => {
    render(
      <AdmissionPolicySummary
        config={LOADED}
        keyNames={{ [KEY_ID]: "Checkout prod" }}
      />,
    );
    const keyCard = cardTitles().find((text) => text.includes("$10"));
    expect(keyCard).toMatch(/^Key · Checkout prod/);
    expect(keyCard).not.toContain(KEY_ID);
  });

  it("keeps the agent card titled by scope and agent name", () => {
    render(<AdmissionPolicySummary config={LOADED} />);
    const agentCard = cardTitles().find((text) => text.includes("$25"));
    expect(agentCard).toMatch(/^Agent · agent-checkout/);
  });
});
