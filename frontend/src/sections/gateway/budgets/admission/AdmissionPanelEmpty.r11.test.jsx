import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import AdmissionCapEditor from "./AdmissionCapEditor";
import { createFakeBackend } from "./testing/serverFake";

const { get, post, context } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  context: { canEdit: true },
}));
vi.mock("src/utils/axios", () => ({
  default: { get, post },
  endpoints: {
    gateway: {
      updateConfig: (id) => `/agentcc/gateways/${id}/update-config/`,
      orgConfig: {
        active: "/agentcc/org-configs/active/",
        create: "/agentcc/org-configs/",
      },
      apiKeys: "/agentcc/api-keys/",
    },
  },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-a" }),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: context.canEdit }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useUpdateConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));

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

const EMPTY = {
  organization: "org-a",
  version: 1,
  budgets: { enabled: true, admission_caps_enabled: false, policy_revision: 0 },
  routing: {},
};

let queryClient;
function panel(config, ledger = "ready") {
  const backend = createFakeBackend({ config, ledger });
  get.mockImplementation(backend.get);
  post.mockImplementation(backend.post);
  render(
    <QueryClientProvider client={queryClient}>
      <AdmissionCapEditor gatewayId="gw-1" />
    </QueryClientProvider>,
  );
  return screen.findByTestId("admission-policy-current");
}

beforeEach(() => {
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  get.mockReset();
  post.mockReset();
  context.canEdit = true;
});
afterEach(() => {
  window.matchMedia = originalMatchMedia;
});

describe.each([
  ["1440", false],
  ["390", true],
])("organization admission panel, empty tile action at %s", (_width, phone) => {
  beforeEach(() => setPhone(phone));

  it("draws Create activation draft as an outlined secondary button", async () => {
    await panel(EMPTY);
    const create = within(screen.getByTestId("admission-empty")).getByRole(
      "button",
      { name: "Create activation draft" },
    );
    expect(create).toHaveClass("MuiButton-outlined");
    expect(create).not.toHaveClass("MuiButton-contained");
  });

  it("keeps the outlined style while the action is disabled", async () => {
    await panel(EMPTY, "absent");
    const create = within(screen.getByTestId("admission-empty")).getByRole(
      "button",
      { name: "Create activation draft" },
    );
    expect(create).toBeDisabled();
    expect(create).toHaveClass("MuiButton-outlined");
  });
});

it("does not describe the empty panel as a saved policy when no config exists", async () => {
  await panel(null);
  expect(screen.getByText("No admission caps configured")).toBeInTheDocument();
  expect(
    screen.queryByText(/this is the saved policy/i),
  ).not.toBeInTheDocument();
});
