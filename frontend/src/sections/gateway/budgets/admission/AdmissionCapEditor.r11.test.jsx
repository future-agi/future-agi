import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";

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
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-a" }),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));

const named = "key-ref-named";
const first = "key-ref-cap";
const second = "key-ref-binding";
const config = {
  organization: "org-a",
  version: 2,
  budgets: {
    enabled: true,
    admission_caps_enabled: true,
    policy_revision: 2,
    agents: { worker: { limit: 25 } },
    key_ids: { [named]: { limit: 10 }, [first]: { limit: 0.000249 } },
  },
  routing: {
    agents: {
      key_bindings: {
        [second]: "worker",
        [first]: "worker",
        [named]: "worker",
      },
    },
  },
};
const keys = [{ gateway_key_id: named, name: "Production", status: "active" }];

async function openDraft() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const backend = createFakeBackend({ config, keys });
  get.mockReset().mockImplementation(backend.get);
  post.mockReset().mockImplementation(backend.post);
  render(
    <QueryClientProvider client={client}>
      <AdmissionCapEditor gatewayId="gw-1" />
    </QueryClientProvider>,
  );
  const summary = await screen.findByTestId("admission-policy-current");
  fireEvent.click(screen.getByTestId("admission-edit"));
  await waitFor(() =>
    expect(screen.getByTestId("admission-keys-status")).toHaveAttribute(
      "data-state",
      "ready",
    ),
  );
  return { draft: screen.getByTestId("admission-draft"), summary };
}

describe("loaded activation draft", () => {
  it("uses the summary names and fallback order for caps and bindings without exposing references", async () => {
    const { summary, draft } = await openDraft();
    for (const label of ["Production", "API key 1", "API key 2"]) {
      expect(summary).toHaveTextContent(label);
      expect(draft).toHaveTextContent(label);
    }
    expect(draft).not.toHaveTextContent(/key-ref|Unknown key/);
    for (const input of within(draft).getAllByRole("textbox")) {
      expect(input.value).not.toMatch(/key-ref/);
    }
    const bindings = within(draft).getByTestId("admission-bindings");
    expect(
      within(bindings)
        .getAllByTestId("admission-binding-key")
        .map((row) => row.textContent),
    ).toEqual([
      expect.stringContaining("API key 2"),
      expect.stringContaining("API key 1"),
      expect.stringContaining("Production"),
    ]);
    expect(
      within(draft).getAllByRole("button", {
        name: "Copy reference for API key 1",
      }).length,
    ).toBeGreaterThan(0);
  });

  it("lets users edit a cap or binding reference explicitly and saves the edited values", async () => {
    const { draft } = await openDraft();
    fireEvent.click(
      within(draft).getByRole("button", { name: "Edit Key 1 reference" }),
    );
    const cap = within(draft).getByLabelText("Key 1 identity");
    expect(cap).toHaveValue(named);
    expect(cap).toHaveFocus();
    fireEvent.change(cap, { target: { value: "replacement-cap" } });
    fireEvent.click(
      within(draft).getByRole("button", {
        name: "Edit Binding 1 key reference",
      }),
    );
    const binding = within(draft).getByLabelText("Binding 1 key ID");
    expect(binding).toHaveValue(second);
    expect(binding).toHaveFocus();
    fireEvent.change(binding, { target: { value: "replacement-binding" } });
    fireEvent.click(within(draft).getByRole("checkbox"));
    fireEvent.click(
      within(draft).getByRole("button", { name: "Activate draft" }),
    );
    await waitFor(() => expect(post).toHaveBeenCalled());
    expect(post.mock.calls[0][1].budgets.key_ids).toHaveProperty(
      "replacement-cap.limit",
      10,
    );
    expect(post.mock.calls[0][1].routing.agents.key_bindings).toHaveProperty(
      "replacement-binding",
      "worker",
    );
  });

  it("explains immediate activation plainly and shows the exact enforced amount in USD", async () => {
    const { draft } = await openDraft();
    expect(draft).toHaveTextContent(
      "Activate draft turns on budgets and applies these caps immediately; other changes in this editor aren't saved.",
    );
    expect(draft).not.toHaveTextContent(
      /micro-dollar|fail-closed|max_tokens|revision-checked|hierarchical budgets/,
    );
    expect(
      within(draft).getByTestId("admission-effective-agents-0"),
    ).toHaveTextContent("Enforced as $25.");
    expect(
      within(draft).getByTestId("admission-effective-key_ids-1"),
    ).toHaveTextContent("Enforced as $0.000248.");
  });
});
