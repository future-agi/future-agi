import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import AdmissionCapEditor from "./AdmissionCapEditor";
import AdmissionPolicySummary from "./AdmissionPolicySummary";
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

const KEY_ID = "gk_prod_7f3a";
const cap = (limit) => ({
  limit,
  period: "daily",
  activated_at: "2026-11-24T00:00:00Z",
});
// Caps on at revision 0: an agent cap with no key linked to it, and a key cap.
const LOADED = {
  organization: "org-a",
  version: 2,
  budgets: {
    enabled: true,
    admission_caps_enabled: true,
    policy_revision: 0,
    fail_mode: "closed",
    no_max_tokens: "clamp",
    agents: { "agent-checkout": cap(25) },
    key_ids: { [KEY_ID]: cap(10) },
  },
  routing: { agents: { unpriced_under_cap: "reject" } },
};
const KEYS = [
  { gateway_key_id: KEY_ID, name: "Checkout prod", status: "active" },
];

const CODES = /\b(402|429)\b|call_cap_unenforceable|agent_budget_exhausted/;

let queryClient;
function panel(config, keys = KEYS) {
  const backend = createFakeBackend({ config, keys });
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
])("organization admission panel, loaded at %s", (_width, phone) => {
  beforeEach(() => setPhone(phone));

  it("shows no status codes or error slugs, only plain sentences", async () => {
    await panel(LOADED);
    const card = screen.getByTestId("admission-cap-policy");
    expect(card.textContent).not.toMatch(CODES);
    expect(within(card).queryAllByTestId("admission-code")).toHaveLength(0);
  });

  it("puts every notice for the loaded policy in one callout", async () => {
    await panel(LOADED);
    const card = screen.getByTestId("admission-cap-policy");
    const alerts = within(card).getAllByRole("alert");
    expect(alerts).toHaveLength(1);
    expect(alerts[0]).toHaveTextContent(
      "no API key is linked to an agent, so the gateway refuses requests from every execution key",
    );
    expect(alerts[0]).toHaveTextContent("Daily caps are on.");
  });

  it("gives a viewer one callout, with who can edit as a plain line", async () => {
    context.canEdit = false;
    await panel(LOADED);
    const card = screen.getByTestId("admission-cap-policy");
    const alerts = within(card).getAllByRole("alert");
    expect(alerts).toHaveLength(1);
    expect(alerts[0]).toHaveTextContent(
      "Ask an Owner or Admin to link keys to agents and activate the policy again.",
    );
    const readOnly = within(card).getByText(
      /Only an Owner or Admin can activate, edit or deactivate admission caps/,
    );
    expect(readOnly.closest('[role="alert"]')).toBeNull();
  });

  it("names the capped key by its key name for a viewer too", async () => {
    context.canEdit = false;
    const summary = await panel(LOADED);
    await waitFor(() => expect(summary).toHaveTextContent("Checkout prod"));
    expect(summary.textContent).not.toContain(KEY_ID);
  });

  it("keeps a viewer's panel quiet when the key list read is refused", async () => {
    context.canEdit = false;
    const refused = Object.assign(new Error("Forbidden"), {
      response: { status: 403 },
    });
    const backend = createFakeBackend({ config: LOADED, keysError: refused });
    get.mockImplementation(backend.get);
    post.mockImplementation(backend.post);
    render(
      <QueryClientProvider client={queryClient}>
        <AdmissionCapEditor gatewayId="gw-1" />
      </QueryClientProvider>,
    );
    const summary = await screen.findByTestId("admission-policy-current");
    await waitFor(() =>
      expect(get.mock.calls.some(([url]) => url === "/agentcc/api-keys/")).toBe(
        true,
      ),
    );
    const card = screen.getByTestId("admission-cap-policy");
    expect(within(card).getAllByRole("alert")).toHaveLength(1);
    expect(summary).toHaveTextContent("API key");
    expect(card.textContent).not.toMatch(/Forbidden|403|Could not read/);
  });

  it("omits a revision of 0 and an activator the server does not record", async () => {
    const summary = await panel(LOADED);
    expect(summary.textContent).not.toMatch(/Revision 0/);
    expect(summary.textContent).not.toMatch(/Not recorded by the server/);
    expect(summary.textContent).not.toMatch(/Activated by/);
  });

  it("names the capped key by its key name", async () => {
    const summary = await panel(LOADED);
    await waitFor(() => expect(summary).toHaveTextContent("Checkout prod"));
    expect(summary.textContent).not.toMatch(/Key \d/);
    expect(summary.textContent).not.toContain(KEY_ID);
  });

  it("falls back to a plain key label, not a numbered one, without the key list", () => {
    render(<AdmissionPolicySummary config={LOADED} />);
    const summary = screen.getByTestId("admission-policy-current");
    expect(summary.textContent).not.toMatch(/Key \d/);
    expect(summary).toHaveTextContent("API key");
    expect(summary.textContent).not.toContain(KEY_ID);
  });
});
