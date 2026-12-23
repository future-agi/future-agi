import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import AdmissionCapEditor from "./AdmissionCapEditor";
import { createFakeBackend } from "./testing/serverFake";

const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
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
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useUpdateConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));

// A synced key whose name is its own gateway key id, and a named one.
const RAW = "3f9c0d2e-key-uuid-e1";
const NAMED = "7a1b-key-uuid-named";
const cap = (limit) => ({
  limit,
  period: "daily",
  activated_at: "2026-11-01T00:00:00Z",
});
const CONFIG = {
  organization: "org-a",
  version: 3,
  budgets: {
    enabled: true,
    admission_caps_enabled: true,
    policy_revision: 5,
    fail_mode: "closed",
    no_max_tokens: "clamp",
    agents: { worker: cap(5) },
    key_ids: { [RAW]: cap(2) },
  },
  routing: {
    agents: {
      key_bindings: { [RAW]: "worker", [NAMED]: "worker" },
      unpriced_under_cap: "reject",
    },
  },
};
const KEYS = [
  { gateway_key_id: RAW, name: RAW, status: "active" },
  { gateway_key_id: NAMED, name: "Support bot", status: "active" },
];

let queryClient;
function panel() {
  const backend = createFakeBackend({ config: CONFIG, keys: KEYS });
  get.mockImplementation(backend.get);
  post.mockImplementation(backend.post);
  render(
    <QueryClientProvider client={queryClient}>
      <AdmissionCapEditor gatewayId="gw-1" />
    </QueryClientProvider>,
  );
  return backend;
}
async function openDraft() {
  panel();
  await screen.findByTestId("admission-policy-current");
  fireEvent.click(screen.getByTestId("admission-edit"));
  await waitFor(() =>
    expect(screen.getByTestId("admission-keys-status")).toHaveAttribute(
      "data-state",
      "ready",
    ),
  );
}

beforeEach(() => {
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  get.mockReset();
  post.mockReset();
});

describe("turning caps off uses one verb and noun", () => {
  it("the button that opens the confirm says Turn off daily caps", async () => {
    panel();
    await screen.findByTestId("admission-policy-current");
    expect(screen.getByTestId("admission-deactivate")).toHaveTextContent(
      "Turn off daily caps",
    );
    expect(screen.queryByText(/Deactivate admission caps/)).toBeNull();
  });
});

describe("a key named by its own id never shows that id", () => {
  it("the current policy reads the key by a label, not its id", async () => {
    await openDraft();
    const summary = screen.getByTestId("admission-policy-current");
    expect(summary.textContent).not.toContain(RAW);
    expect(summary.textContent).toContain("Support bot");
  });

  it("the summary and the bindings editor give the key the same label", async () => {
    await openDraft();
    const summary = screen.getByTestId("admission-policy-current");
    const editor = screen.getByTestId("admission-bindings");
    expect(within(summary).getAllByText(/Unnamed key/).length).toBeGreaterThan(
      0,
    );
    expect(within(editor).getAllByText(/Unnamed key/).length).toBeGreaterThan(
      0,
    );
  });

  it("bound rows read the key by name with a Copy reference, not the id", async () => {
    await openDraft();
    const editor = screen.getByTestId("admission-bindings");
    for (const input of within(editor).queryAllByRole("textbox"))
      expect(input).not.toHaveValue(RAW);
    for (const input of within(editor).queryAllByRole("textbox"))
      expect(input).not.toHaveValue(NAMED);
    expect(editor.textContent).not.toContain(RAW);
    expect(within(editor).getByText("Support bot")).toBeInTheDocument();
    expect(
      within(editor).getByRole("button", {
        name: "Copy reference for Support bot",
      }),
    ).toBeInTheDocument();
  });

  it("a duplicate binding warning names no key id", async () => {
    await openDraft();
    fireEvent.click(screen.getByRole("button", { name: "Add binding" }));
    const editor = screen.getByTestId("admission-bindings");
    const keyFields = within(editor).getAllByRole("textbox", {
      name: /key ID/,
    });
    fireEvent.change(keyFields[keyFields.length - 1], {
      target: { value: NAMED },
    });
    const agentFields = within(editor).getAllByRole("textbox", {
      name: /agent/,
    });
    fireEvent.change(agentFields[agentFields.length - 1], {
      target: { value: "worker" },
    });
    const warning = await screen.findByTestId("admission-validation");
    expect(warning.textContent).toMatch(/duplicate binding/i);
    expect(warning.textContent).not.toContain(NAMED);
  });
});
