import React from "react";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { renderWithRouter } from "src/utils/test-utils";
import BudgetCapDeepLink from "./BudgetCapDeepLink";

// A budget link to a workspace's agent keys, through the real hook and the
// app's own endpoint table: only the requests are answered here.
const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn() }));
vi.mock("src/utils/axios", async () => ({
  ...(await vi.importActual("src/utils/axios")),
  default: http,
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationId: "org-a",
    currentOrganizationName: "Org A",
  }),
}));
vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default" }),
}));

const WORKSPACE = "11111111-1111-4111-8111-111111111111";
const POLICY_URL = `/agentcc/mcp/service/workspaces/${WORKSPACE}/agent-key-policy/`;
// What WorkspaceAgentKeyPolicyView answers to GET and PUT
// (futureagi/agentcc/views/ee_agent_key_policy.py _describe).
const answer = (over) => ({
  data: {
    status: true,
    result: {
      workspace: WORKSPACE,
      budget_usd: "50.00",
      budget_period: "monthly",
      default: true,
      scopes: "mcp,models",
      lifetime_days: 90,
      org_cap: 20,
      live_agent_keys: 0,
      ...over,
    },
  },
});

beforeEach(() => {
  vi.clearAllMocks();
  http.get.mockResolvedValue(answer());
  http.put.mockResolvedValue(answer({ budget_usd: "60.00", default: false }));
});

it("opens the workspace's agent key budget and raises it", async () => {
  renderWithRouter(<BudgetCapDeepLink />, {
    route: `/dashboard/gateway/budgets?level=agent_key&id=${WORKSPACE}&org=org-a`,
  });
  const input = await screen.findByLabelText("New limit (USD)");
  expect(screen.getByText("Workspace agent key budget")).toBeInTheDocument();
  // The gateway enforces this budget by itself: daily caps play no part.
  expect(screen.queryByText(/admission cap/i)).toBeNull();
  expect(http.get).toHaveBeenCalledWith(
    POLICY_URL,
    expect.objectContaining({ headers: { "X-Organization-Id": "org-a" } }),
  );
  fireEvent.change(input, { target: { value: "60" } });
  fireEvent.click(screen.getByRole("button", { name: "Raise cap" }));
  await waitFor(() =>
    expect(http.put).toHaveBeenCalledWith(
      POLICY_URL,
      { budget_usd: "60.00", budget_period: "monthly" },
      expect.objectContaining({ headers: { "X-Organization-Id": "org-a" } }),
    ),
  );
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
});
