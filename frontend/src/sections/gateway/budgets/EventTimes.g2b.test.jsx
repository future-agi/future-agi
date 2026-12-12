import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import BudgetEnforcementCard from "./BudgetEnforcementCard";
import AdmissionPolicySummary from "./admission/AdmissionPolicySummary";

// G2b: a cap's activation is an event: absolute, in a <time> with a title.
// The Budgets card reads key names for its key caps.
vi.mock("../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({ data: [] }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: null }),
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useUpdateConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const NOW = new Date(2026, 10, 24, 12, 0, 0);
const AT = new Date(2026, 10, 20, 10, 0, 12);
const cap = (limit) => ({
  limit,
  period: "daily",
  activated_at: AT.toISOString(),
});

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
});
afterEach(() => vi.useRealTimers());

const expectRuled = (t) => {
  expect(t).toBeTruthy();
  expect(t).toHaveTextContent("Nov 20, 10:00 AM");
  expect(t.getAttribute("title")).toMatch(/Nov 20, 2026, 10:00:12 AM/);
};

describe("Cap activation times (G2b)", () => {
  it("BudgetEnforcementCard: 'counts spend admitted since' reads a <time>", () => {
    const { container } = render(
      <BudgetEnforcementCard
        budgets={{
          enabled: true,
          admission_caps_enabled: true,
          agents: { worker: cap(5) },
          key_ids: { stable: cap(2) },
        }}
        sectionsEnforced={["budgets"]}
      />,
    );
    const stamps = [...container.querySelectorAll("time")];
    expect(stamps).toHaveLength(2);
    stamps.forEach(expectRuled);
    expect(screen.getAllByText(/counts spend admitted since/)).toHaveLength(2);
    expect(container.textContent).not.toContain(AT.toISOString());
  });

  it("AdmissionPolicySummary: the Activated column reads a <time>", () => {
    const { container } = render(
      <AdmissionPolicySummary
        config={{
          organization: "org-a",
          version: 4,
          budgets: {
            enabled: true,
            admission_caps_enabled: true,
            policy_revision: 7,
            agents: { worker: cap(5) },
          },
          routing: {},
        }}
      />,
    );
    const t = container.querySelector("table time");
    expectRuled(t);
    expect(container.textContent).not.toContain(AT.toISOString());
  });
});
