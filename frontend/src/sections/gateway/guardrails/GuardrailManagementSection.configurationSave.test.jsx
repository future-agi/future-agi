// Guardrails > Configuration sends only what changed in the guardrails, through
// update-config. A section stored as a policy-synced checks list with a
// credentialed rule beside it keeps both, as stored, when only Fail Open changes.
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { renderPage } from "./__tests__/helpers";
import GuardrailManagementSection from "./GuardrailManagementSection";

const { post, params, stored } = vi.hoisted(() => ({
  post: vi.fn(),
  params: { tab: "configuration" },
  stored: { guardrails: null },
}));

vi.mock("src/utils/logger", () => ({ logger: { warn: vi.fn() } }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, post } };
});
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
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
    data: {
      version: 3,
      guardrails: stored.guardrails,
      privacy: { retention: { request_log_days: 30 } },
    },
    isLoading: false,
  }),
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

describe("Guardrails > Configuration Save and activate", () => {
  beforeEach(() => {
    post.mockReset();
    post.mockResolvedValue({ data: { result: { version: 4 } } });
    stored.guardrails = {
      fail_open: false,
      pipeline_mode: "parallel",
      timeout_ms: 1000,
      checks: POLICY_CHECKS,
      rules: [PARTNER_RULE],
    };
  });

  it("sends Fail Open alone: not the checks, the rule beside them, or the days that logs are kept", async () => {
    const user = userEvent.setup();
    renderPage(<GuardrailManagementSection />);

    await user.click(screen.getByRole("checkbox", { name: /fail open/i }));
    await user.click(screen.getByRole("button", { name: "Save and activate" }));

    expect(post).toHaveBeenCalledTimes(1);
    expect(post.mock.calls[0].slice(0, 2)).toEqual([
      "/agentcc/gateways/gw-1/update-config/",
      { guardrails: { fail_open: true }, expected_version: 3 },
    ]);
  });

  // checks: {} is what a rule switch stores beside it.
  it.each([
    ["with the empty checks a switch leaves", { checks: {} }],
    ["never switched", {}],
  ])("removes the last rule, %s", async (_state, carrier) => {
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
    const user = userEvent.setup();
    renderPage(<GuardrailManagementSection />);

    await user.click(screen.getByRole("button", { name: /^Remove/ }));
    await user.click(
      await screen.findByRole("button", { name: "Remove from draft" }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: /^Remove/ })).toBeNull(),
    );
    await user.click(screen.getByRole("button", { name: "Save and activate" }));

    expect(post).toHaveBeenCalledTimes(1);
    expect(post.mock.calls[0].slice(0, 2)).toEqual([
      "/agentcc/gateways/gw-1/update-config/",
      { guardrails: { rules: [] }, expected_version: 3 },
    ]);
  });

  it("shows the saved settings after a save, not the edit it was made from", async () => {
    const user = userEvent.setup();
    const view = renderPage(<GuardrailManagementSection />);
    const failOpen = () => screen.getByRole("checkbox", { name: /fail open/i });
    await user.click(failOpen());
    await user.click(screen.getByRole("button", { name: "Save and activate" }));
    await waitFor(() =>
      expect(screen.queryByText(/You have unsaved changes/)).toBeNull(),
    );

    // Another admin turns it off again: the next read is what the page shows.
    stored.guardrails = { ...stored.guardrails, fail_open: true };
    view.rerender(<GuardrailManagementSection />);
    expect(failOpen()).toBeChecked();
    stored.guardrails = { ...stored.guardrails, fail_open: false };
    view.rerender(<GuardrailManagementSection />);
    expect(failOpen()).not.toBeChecked();
  });
});

it.each(["-5", "0", "99", "60001", "999999999"])("TH-16972 refuses timeout %s and saves a corrected value", async (value) => {
  const user = userEvent.setup();
  post.mockReset();
  post.mockResolvedValue({ data: { result: { version: 4 } } });
  stored.guardrails = { timeout_ms: 1000, checks: {} };
  renderPage(<GuardrailManagementSection />);
  const input = screen.getByLabelText("Timeout (ms)");
  await user.clear(input);
  await user.type(input, value);
  expect(input).toBeInvalid();
  expect(screen.getByRole("button", { name: "Save and activate" })).toBeDisabled();
  expect(post).not.toHaveBeenCalled();
  await user.clear(input);
  await user.type(input, "3000");
  await user.click(screen.getByRole("button", { name: "Save and activate" }));
  expect(post.mock.lastCall[1]).toMatchObject({ guardrails: { timeout_ms: 3000 } });
});
