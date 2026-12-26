/* eslint-disable react/prop-types -- stand-ins take the real components' props */
// The keys drawer and Get started list custom models as AI Providers does:
// all of them, and a delete dialog that says "custom model".
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import {
  customModelPage,
  customModelRow,
} from "src/api/model/__tests__/customModelPages";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: mocks.get, delete: vi.fn() },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15, currentOrganizationId: "org-1" }),
}));
vi.mock("src/sections/gateway/models/hooks/useManagedModels", () => ({
  useManagedModelsStatus: () => ({ data: undefined, isLoading: true }),
}));
vi.mock("notistack", async (original) => ({
  ...(await original()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
// The card itself is covered by AIProviders.cards.test.jsx.
vi.mock("src/components/custom-model-dropdown/CustomModalKeyCard", () => ({
  default: ({ data, onDeleteClick }) => (
    <button type="button" onClick={onDeleteClick}>
      {data.user_model_id}
    </button>
  ),
}));

import { endpoints } from "src/utils/axios";
import KeysDrawer from "../KeysDrawer";
import KeySection from "src/sections/get-started/setup-steps/InitialSetupOptions/KeySection";

const MODELS = Array.from({ length: 56 }, (_, i) =>
  customModelRow({ id: `cm-${i}`, user_model_id: `model-${55 - i}` }),
);

beforeEach(() => {
  mocks.get.mockImplementation(async (url, config) => {
    if (url === endpoints.develop.apiKey.status) {
      return { data: { result: { providers: [] } } };
    }
    if (url === endpoints.settings.customModal.getCustomModal) {
      return { data: customModelPage(MODELS, config?.params) };
    }
    throw new Error(`unexpected GET ${url}`);
  });
});

describe.each([
  ["the keys drawer", () => <KeysDrawer open onClose={vi.fn()} />],
  ["Get started", () => <KeySection setCurrentLabel={vi.fn()} />],
])("custom models in %s", (_, ui) => {
  it("shows the oldest too and names what it deletes", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(<QueryClientProvider client={client}>{ui()}</QueryClientProvider>);

    const oldest = await screen.findByRole("button", { name: "model-0" });
    expect(screen.getAllByRole("button", { name: /^model-/ })).toHaveLength(56);

    fireEvent.click(oldest);
    const dialog = await screen.findByRole("dialog", {
      name: "Delete custom model",
    });
    expect(
      within(dialog).getByText(
        "Are you sure you want to delete this custom model?",
      ),
    ).toBeInTheDocument();
  });
});
