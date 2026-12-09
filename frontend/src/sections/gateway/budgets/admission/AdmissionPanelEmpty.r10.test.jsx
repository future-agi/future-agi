import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import AdmissionCapEditor from "./AdmissionCapEditor";
import { createFakeBackend } from "./testing/serverFake";
import { LEDGER_MESSAGE } from "./useAdmissionPolicy";

const { get, post, context } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  context: { canEdit: true },
}));
vi.mock("src/utils/axios", () => ({
  default: { get, post },
  endpoints: {
    gateway: {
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

const CODES = /\b(402|429)\b|call_cap_unenforceable|agent_budget_exhausted/;

let queryClient;
function panel(config, ledger = "ready") {
  const backend = createFakeBackend({ config, ledger });
  get.mockImplementation(backend.get);
  post.mockImplementation(backend.post);
  render(
    <QueryClientProvider client={queryClient}>
      <AdmissionCapEditor />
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
])("organization admission panel, empty at %s", (_width, phone) => {
  beforeEach(() => setPhone(phone));

  it("puts the one create action inside the empty tile", async () => {
    await panel(EMPTY);
    const tile = screen.getByTestId("admission-empty");
    expect(tile).toHaveTextContent("No admission caps configured");
    const create = within(tile).getByRole("button", {
      name: "Create activation draft",
    });
    expect(create).toBeEnabled();
    expect(
      screen.getAllByRole("button", { name: "Create activation draft" }),
    ).toHaveLength(1);
  });

  it("shows no codes, revision 0 or unknown activator while empty", async () => {
    await panel(EMPTY);
    const card = screen.getByTestId("admission-cap-policy");
    expect(card.textContent).not.toMatch(CODES);
    expect(card.textContent).not.toMatch(
      /Revision 0|Not recorded|Activated by/,
    );
    expect(within(card).queryAllByRole("alert")).toHaveLength(0);
  });

  it("gives a viewer the tile with one line and no action", async () => {
    context.canEdit = false;
    await panel(EMPTY);
    const tile = screen.getByTestId("admission-empty");
    expect(within(tile).queryByRole("button")).toBeNull();
    expect(tile).toHaveTextContent(/Owner or Admin/);
  });

  it("tells a viewer who can set caps once, in the tile", async () => {
    context.canEdit = false;
    await panel(EMPTY);
    const card = screen.getByTestId("admission-cap-policy");
    expect(card.textContent.match(/Owner or Admin/g)).toHaveLength(1);
    expect(within(card).queryAllByRole("alert")).toHaveLength(0);
  });

  it("puts the reason a disabled create action is off in the tile, under it", async () => {
    await panel(EMPTY, "absent");
    const tile = screen.getByTestId("admission-empty");
    const create = within(tile).getByRole("button", {
      name: "Create activation draft",
    });
    expect(create).toBeDisabled();
    expect(tile).toHaveTextContent(LEDGER_MESSAGE);
    expect(create).toHaveAccessibleDescription(LEDGER_MESSAGE);
    const card = screen.getByTestId("admission-cap-policy");
    expect(within(card).queryAllByRole("alert")).toHaveLength(0);
    expect(card.textContent.split(LEDGER_MESSAGE)).toHaveLength(2);
  });

  it("sizes the create action like other empty-state actions", async () => {
    await panel(EMPTY);
    const create = within(screen.getByTestId("admission-empty")).getByRole(
      "button",
      { name: "Create activation draft" },
    );
    expect(create).toHaveStyle({ minHeight: "32px", borderRadius: "6px" });
  });

  it("titles a draft on a never-saved policy without a revision", async () => {
    await panel(EMPTY);
    fireEvent.click(
      screen.getByRole("button", { name: "Create activation draft" }),
    );
    const draft = await screen.findByTestId("admission-draft");
    expect(draft).toHaveTextContent("Local draft");
    expect(draft.textContent).not.toMatch(/revision 0/i);
  });
});
