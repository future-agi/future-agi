// Guardrails > Configuration saves the whole section with POST org-configs.
// A section stored as a policy-synced checks list with a credentialed rule
// beside it keeps both, as stored, when only Fail Open changes.
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { renderPage } from "./__tests__/helpers";
import GuardrailManagementSection from "./GuardrailManagementSection";

const { mutate, params, stored } = vi.hoisted(() => ({
  mutate: vi.fn(),
  params: { tab: "configuration" },
  stored: { guardrails: null },
}));

vi.mock("src/utils/logger", () => ({ logger: { warn: vi.fn() } }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => params,
  useNavigate: () => vi.fn(),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1", isLoading: false }),
}));
vi.mock("../providers/hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({
    data: { version: 3, guardrails: stored.guardrails },
    isLoading: false,
  }),
  useCreateOrgConfig: () => ({ mutate, isPending: false }),
}));
vi.mock("./hooks/useGuardrailsOff", () => ({
  useGuardrailsOff: () => false,
}));

const POLICY_CHECKS = [
  {
    name: "pii-detection",
    enabled: true,
    action: "block",
    threshold: 0.8,
    config: {},
    _policy: "policy-checks",
    _policy_name: "Policy checks",
    _mode: "enforce",
    _scope: "global",
  },
];
const PARTNER_RULE = {
  name: "lakera-guard",
  stage: "pre",
  mode: "sync",
  action: "block",
  threshold: 0.8,
  enabled: true,
  config: { provider: "lakera", api_key: "__encrypted__" },
  _policy: "policy-ui",
};

describe("Guardrails > Configuration Save & Activate", () => {
  beforeEach(() => {
    mutate.mockReset();
    stored.guardrails = {
      fail_open: false,
      pipeline_mode: "parallel",
      timeout_ms: 1000,
      checks: POLICY_CHECKS,
      rules: [PARTNER_RULE],
    };
  });

  it("keeps the policy checks list and the rule beside it when Fail Open changes", async () => {
    const user = userEvent.setup();
    renderPage(<GuardrailManagementSection />);

    await user.click(screen.getByRole("checkbox", { name: /fail open/i }));
    await user.click(screen.getByRole("button", { name: "Save & Activate" }));

    expect(mutate).toHaveBeenCalledTimes(1);
    const { guardrails } = mutate.mock.calls[0][0];
    expect(guardrails.fail_open).toBe(true);
    expect(guardrails.checks).toEqual(POLICY_CHECKS);
    expect(guardrails.rules).toEqual([PARTNER_RULE]);
  });

  // `checks: {}` is what a rule's switch on the Rules tab stores beside it.
  it.each([
    ["with the empty checks a switch leaves", { checks: {} }],
    ["never switched", {}],
  ])("removes the last rule, %s", async (_state, carrier) => {
    const user = userEvent.setup();
    stored.guardrails = {
      ...carrier,
      rules: [
        {
          name: "keyword-blocklist",
          stage: "pre",
          mode: "sync",
          action: "block",
          threshold: 0.8,
          enabled: true,
          config: { words: ["internal only"] },
        },
      ],
    };
    renderPage(<GuardrailManagementSection />);

    await user.click(screen.getByRole("button", { name: /^Remove/ }));
    await user.click(
      await screen.findByRole("button", { name: "Remove from draft" }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: /^Remove/ })).toBeNull(),
    );
    await user.click(screen.getByRole("button", { name: "Save & Activate" }));

    expect(mutate.mock.calls[0][0].guardrails).toEqual({
      ...carrier,
      rules: [],
    });
  });
});
