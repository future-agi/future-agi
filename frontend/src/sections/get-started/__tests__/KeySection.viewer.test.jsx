// Get started > Add Keys for a Viewer: the server refuses every new, changed
// or deleted key (POST /model-hub/api-keys/ answers 403), so the real cards
// show what is set up with every field and button off.
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import {
  customModelPage,
  customModelRow,
} from "src/api/model/__tests__/customModelPages";
import { AuthContext } from "src/auth/context/jwt/auth-context";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: mocks.get, post: vi.fn(), delete: vi.fn() },
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 1, currentOrganizationId: "org-1" }),
}));
vi.mock("src/sections/gateway/models/hooks/useManagedModels", () => ({
  useManagedModelsStatus: () => ({ data: undefined, isLoading: true }),
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

import { endpoints } from "src/utils/axios";
import KeySection from "../setup-steps/InitialSetupOptions/KeySection";

const REASON =
  "Viewers can't add or change provider keys. Ask a workspace admin for Member access.";

// GetProviderStatusView (model_hub/views/develop_dataset.py): one saved key,
// one provider without a key of each kind.
const provider = (row) => ({
  has_key: false,
  masked_key: null,
  logo_url: null,
  type: "text",
  id: null,
  auth_failed_at: null,
  ...row,
});
const PROVIDERS = [
  provider({
    provider: "openai",
    display_name: "Openai",
    has_key: true,
    masked_key: "sk-****abcd",
    id: "5f0c7a1e-1111-4c8f-9a8e-0e2f8d1d2c3e",
  }),
  provider({ provider: "anthropic", display_name: "Anthropic" }),
  provider({ provider: "azure", display_name: "Azure", type: "json" }),
];
const MODELS = [
  customModelRow({ id: "cm-1", user_model_id: "my-own-model" }),
  customModelRow({
    id: "cm-2",
    user_model_id: "model-without-config",
    config_json: null,
  }),
];

const show = (role) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const { container } = render(
    <AuthContext.Provider value={{ user: {}, authenticated: true, role }}>
      <QueryClientProvider client={client}>
        <KeySection setCurrentLabel={vi.fn()} />
      </QueryClientProvider>
    </AuthContext.Provider>,
  );
  return () => [
    ...container.querySelectorAll("fieldset button, fieldset input"),
  ];
};

beforeEach(() => {
  mocks.get.mockImplementation(async (url, config) => {
    if (url === endpoints.develop.apiKey.status)
      return { data: { status: true, result: { providers: PROVIDERS } } };
    if (url === endpoints.settings.customModal.getCustomModal)
      return { data: customModelPage(MODELS, config?.params) };
    throw new Error(`unexpected GET ${url}`);
  });
});

describe("Get started provider keys by role", () => {
  it.each(["Viewer", "workspace_viewer"])(
    "shows a %s what is set up, with every field and button off",
    async (role) => {
      const controls = show(role);

      expect(await screen.findByText("my-own-model")).toBeInTheDocument();
      expect(await screen.findByText("OpenAI")).toBeInTheDocument();
      expect(screen.getByText(REASON)).toBeInTheDocument();
      expect(controls().length).toBeGreaterThan(8);
      controls().forEach((control) => expect(control).toBeDisabled());
      expect(screen.getByRole("button", { name: "Skip" })).toBeEnabled();
    },
  );

  it.each(["Owner", "Member", "workspace_member"])(
    "lets a %s add, edit and delete",
    async (role) => {
      show(role);

      expect(await screen.findByText("my-own-model")).toBeInTheDocument();
      expect(await screen.findByText("OpenAI")).toBeInTheDocument();
      expect(screen.queryByText(REASON)).toBeNull();
      expect(screen.getByRole("button", { name: "Edit key" })).toBeEnabled();
      expect(screen.getByRole("button", { name: "Delete key" })).toBeEnabled();
      // Azure and the model without a configuration.
      const add = screen.getAllByRole("button", { name: "Add" });
      expect(add).toHaveLength(2);
      add.forEach((button) => expect(button).toBeEnabled());
    },
  );

  it("lets a Viewer read the providers again after a failed read", async () => {
    mocks.get.mockRejectedValue(new Error("offline"));
    const controls = show("Viewer");

    await vi.waitFor(() => expect(controls()).toHaveLength(1));
    expect(controls()[0]).toBeEnabled();
  });
});
