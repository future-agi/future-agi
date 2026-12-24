import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import AdmissionCapEditor from "./AdmissionCapEditor";
import BudgetEnforcementCard from "../BudgetEnforcementCard";
import { createFakeBackend } from "./testing/serverFake";

// R5 (g3) rule fixes; setup copied from CapsWordingRuled.
// What daily caps do in this release, word for word: the caps-on sentences,
// the unbound-key line where an agent has a daily cap, and a Deactivate
// confirm that says caps can't be turned back on.
const { get, post, context } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  context: { canEdit: true },
}));
// The Budgets card reads key names for its key caps.
vi.mock("../../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({ data: [] }),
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

const cap = (limit) => ({
  limit,
  period: "daily",
  activated_at: "2026-11-01T00:00:00Z",
});
function config({ enabled = true, agents = true } = {}) {
  return {
    organization: "org-a",
    version: 3,
    budgets: {
      enabled: true,
      admission_caps_enabled: enabled,
      policy_revision: 5,
      fail_mode: "closed",
      no_max_tokens: "clamp",
      ...(agents ? { agents: { worker: cap(5) } } : {}),
      key_ids: { stable: cap(2) },
    },
    routing: {
      agents: {
        key_bindings: agents ? { stable: "worker" } : {},
        unpriced_under_cap: "reject",
      },
    },
  };
}

let queryClient;
let backend;
function panel(cfg) {
  backend = createFakeBackend({ config: cfg, ledger: "absent" });
  get.mockImplementation(backend.get);
  post.mockImplementation(backend.post);
  return render(
    <QueryClientProvider client={queryClient}>
      <AdmissionCapEditor gatewayId="gw-1" />
    </QueryClientProvider>,
  );
}
const loaded = () => screen.findByTestId("admission-policy-current");

beforeEach(() => {
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  get.mockReset();
  post.mockReset();
  context.canEdit = true;
});

const original = window.matchMedia;
function setNarrow(narrow) {
  window.matchMedia = vi.fn((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
}
afterEach(() => {
  window.matchMedia = original;
});

describe("R5 deactivate confirm (D4)", () => {
  it("title and red button share the verb, one consequence line, an X closes", async () => {
    panel(config());
    await loaded();
    fireEvent.click(screen.getByTestId("admission-deactivate"));
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText("Turn off daily caps?"),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByRole("button", { name: "Turn off daily caps" }),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText("You can't turn them back on in this release."),
    ).toBeInTheDocument();
    expect(dialog.textContent).not.toMatch(/stale revision/);
    expect(
      within(dialog).getByRole("button", { name: /close/i }),
    ).toBeInTheDocument();
  });
});

describe("R5 raw ids stay off the policy summary (A6)", () => {
  it("shows agent names and keys behind Copy reference, not key ids", async () => {
    panel(config());
    const summary = await loaded();
    const text = summary.textContent;
    // An agent's name is content and stays visible; a key id is opaque.
    expect(text).toMatch(/worker/);
    expect(text).not.toMatch(/stable/);
    expect(
      within(summary).getAllByRole("button", { name: /copy reference/i })
        .length,
    ).toBeGreaterThanOrEqual(1);
    expect(within(summary).queryByText("Key ID")).toBeNull();
  });

  it("the activation column header does not claim UTC", async () => {
    panel(config());
    const summary = await loaded();
    expect(
      within(summary).getByRole("columnheader", { name: "First activated" }),
    ).toBeInTheDocument();
  });

  it("the Budgets card names each cap with a formatted amount", () => {
    render(
      <BudgetEnforcementCard
        gatewayId="default"
        budgets={config().budgets}
        sectionsEnforced={["budgets"]}
      />,
    );
    const card = screen.getByLabelText("Admission caps");
    // An agent cap reads as the agent name its requests send; a key's raw id
    // stays behind Copy reference.
    expect(card.textContent).not.toMatch(/stable/);
    expect(card.textContent).toMatch(/Agent worker: \$5\.00 daily/);
    expect(
      within(card).getAllByRole("button", { name: /copy reference/i }),
    ).toHaveLength(1);
  });
});

describe("R5 admission tables at 390 (shell contract 5)", () => {
  it("renders stacked cards, no table, below 640", async () => {
    setNarrow(true);
    panel(config());
    const summary = await loaded();
    expect(within(summary).queryByRole("table")).toBeNull();
    expect(
      within(summary).getAllByTestId("stacked-row-card").length,
    ).toBeGreaterThanOrEqual(3);
  });

  it("keeps the tables at 640 and up", async () => {
    setNarrow(false);
    panel(config());
    const summary = await loaded();
    expect(within(summary).getAllByRole("table")).toHaveLength(2);
  });
});

describe("R5 Org config words", () => {
  it("the Budgets card caption says Org config in sentence case", () => {
    render(
      <BudgetEnforcementCard
        gatewayId="default"
        budgets={{ enabled: true }}
        sectionsEnforced={["budgets"]}
      />,
    );
    expect(
      screen.getByText(
        "Set for this organization here or in Org config > Budgets.",
      ),
    ).toBeInTheDocument();
  });
});
