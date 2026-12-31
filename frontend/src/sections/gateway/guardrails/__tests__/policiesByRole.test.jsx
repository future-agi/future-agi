// Guardrails > Policies by role. The policy API takes changes from an
// organization Member and refuses a Viewer (agentcc/views/guardrail_policy.py,
// GatewaySettingsWritePermissionMixin), so the page does not tell a Member
// that only an Owner or Admin can make changes, and is read-only for a Viewer.
import React from "react";
import { act, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { renderPage } from "./helpers";
import GuardrailManagementSection from "../GuardrailManagementSection";
import {
  GATEWAY_ADMIN_NOTICE,
  GATEWAY_VIEWER_POLICIES_REASON,
} from "../../constants/gatewayAdmin";

const state = vi.hoisted(() => ({ level: 3, policies: [], tab: "policies" }));

vi.mock("src/utils/logger", () => ({ logger: { warn: vi.fn() } }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: state.level }),
}));
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ tab: state.tab }),
  useNavigate: () => vi.fn(),
}));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1", isLoading: false }),
}));
vi.mock("../hooks/useGuardrailsOff", () => ({ useGuardrailsOff: () => false }));
vi.mock("../rules/RulesView", () => ({ default: () => <div>rules view</div> }));
vi.mock("../../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({
    data: [
      { id: "key-1", name: "Staging", keyPrefix: "sk-a", status: "active" },
    ],
  }),
}));
vi.mock("../hooks/useGuardrailPolicies", () => {
  const write = () => ({ mutateAsync: vi.fn(), isPending: false });
  return {
    useGuardrailPolicies: () => ({
      data: state.policies,
      isLoading: false,
      isError: false,
    }),
    useCreateGuardrailPolicy: write,
    useUpdateGuardrailPolicy: write,
    useDeleteGuardrailPolicy: write,
  };
});

// One policy as the API lists it (agentcc/serializers/guardrail_policy.py).
const POLICY = {
  id: "p1",
  organization: "org-1",
  name: "Staging policy",
  description: "",
  scope: "key",
  checks: [
    {
      name: "keyword-blocklist",
      enabled: true,
      action: "block",
      threshold: 0.8,
      config: { words: ["internal only"] },
    },
  ],
  mode: "monitor",
  is_active: true,
  priority: 0,
  applied_keys: ["key-1"],
  applied_projects: [],
  runs_on_gateway: true,
  created_at: "2026-12-24T10:00:00Z",
  updated_at: "2026-12-24T10:00:00Z",
  guardrail_remediation_error: null,
};

// The frame loads its notice on demand: wait for it, so a page without the
// line has rendered it, not merely not yet.
async function open() {
  renderPage(<GuardrailManagementSection />);
  await act(async () => {
    await import("../../components/GatewayAdminNotice");
  });
}

const activeSwitch = () =>
  within(screen.getByTestId("guardrail-policy-row-p1")).getByRole("checkbox");

describe("Guardrails > Policies by role", () => {
  beforeEach(() => {
    state.level = 3;
    state.policies = [POLICY];
    state.tab = "policies";
  });

  it("keeps every control for a Member and does not say Owner or Admin only", async () => {
    await open();
    expect(screen.getByRole("button", { name: "New policy" })).toBeEnabled();
    expect(activeSwitch()).toBeEnabled();
    expect(screen.queryByText(GATEWAY_ADMIN_NOTICE)).toBeNull();
    expect(screen.queryByText(GATEWAY_VIEWER_POLICIES_REASON)).toBeNull();
  });

  it("still tells a Member so on the Rules tab, whose writes need an Admin", async () => {
    state.tab = undefined;
    await open();
    expect(await screen.findByText(GATEWAY_ADMIN_NOTICE)).toBeInTheDocument();
  });

  it("lets a Viewer read a policy, change nothing, and says why", async () => {
    const user = userEvent.setup();
    state.level = 1;
    await open();
    expect(
      screen.getByText(GATEWAY_VIEWER_POLICIES_REASON),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "New policy" })).toBeDisabled();
    expect(activeSwitch()).toBeDisabled();
    await user.click(
      screen.getByRole("button", { name: "Actions for Staging policy" }),
    );
    expect(screen.getByRole("menuitem", { name: "Delete" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));
    expect(
      await screen.findByRole("button", { name: "Save policy" }),
    ).toBeDisabled();
  });

  it("offers a Viewer no first policy, and names the tab that exists", async () => {
    state.level = 1;
    state.policies = [];
    await open();
    expect(screen.getByRole("button", { name: "New policy" })).toBeDisabled();
    expect(
      screen.getByText(/Org-wide checks are set on the Rules tab\./),
    ).toBeInTheDocument();
  });
});
