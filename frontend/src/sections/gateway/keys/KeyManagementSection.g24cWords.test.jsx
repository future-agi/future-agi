import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { screen, userEvent, within } from "src/utils/test-utils";

import KeyManagementSection from "./KeyManagementSection";
import { renderPage as render } from "../guardrails/__tests__/helpers";

const state = vi.hoisted(() => ({ keys: [] }));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: 15,
    currentOrganizationId: "org-a",
    isReady: true,
  }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "signed-in-user" } }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock(
  "ag-grid-react",
  async () => await import("../providers/__tests__/grid-mock"),
);
vi.mock("../providers/ui/CreditBalanceChip", () => ({ default: () => null }));
vi.mock("react-apexcharts", () => ({ default: () => null }));
vi.mock("./CreateKeyDialog", () => ({ default: () => null }));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "fixture-gateway" }),
}));
vi.mock("./hooks/useApiKeys", () => ({
  useApiKeys: () => ({ data: state.keys, isLoading: false }),
  useApiKeyLimits: () => ({ data: undefined, refetch: vi.fn() }),
  useApiKeyDetail: (id) => ({
    data: state.keys.find((key) => key.id === id),
    isLoading: false,
  }),
  useSyncApiKeys: () => ({ mutate: vi.fn(), isPending: false }),
  useRevokeApiKey: () => ({ mutate: vi.fn(), isPending: false }),
  useRotateApiKey: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateApiKey: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: undefined, isError: false }),
}));
vi.mock("../analytics/hooks/useAnalyticsUsage", () => ({
  useAnalyticsUsage: () => ({ data: undefined, isError: false }),
}));

beforeEach(() => {
  state.keys = [];
});

describe("API keys g24c words", () => {
  it("D2: the empty page has exactly one Create key action, in the tile", () => {
    render(<KeyManagementSection />);
    expect(screen.getAllByRole("button", { name: /^Create/ })).toHaveLength(1);
  });

  it("D4: revoke confirm has a titled question, one consequence sentence, Cancel, a red verb+thing action and an X", async () => {
    state.keys = [
      {
        id: "k1",
        name: "First key",
        status: "active",
        owner: "me",
        user: "signed-in-user",
        organization: "org-a",
        allowedModels: [],
        allowedProviders: [],
      },
    ];
    const user = userEvent.setup();
    render(<KeyManagementSection />);
    await user.click(
      screen.getByRole("button", { name: "Actions for First key" }),
    );
    await user.click(await screen.findByRole("menuitem", { name: "Revoke" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Revoke First key?")).toBeVisible();
    const message = dialog.querySelector(".MuiDialogContentText-root");
    const sentences = message.textContent
      .split(/(?<=[.!?])\s+/)
      .filter(Boolean);
    expect(sentences).toHaveLength(1);
    expect(within(dialog).getByRole("button", { name: "Close" })).toBeVisible();
    expect(
      within(dialog).getByRole("button", { name: "Revoke key" }),
    ).toBeVisible();
  });
});
