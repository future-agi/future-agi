import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { screen, userEvent, within } from "src/utils/test-utils";

import KeyManagementSection from "./KeyManagementSection";
import { renderPage as render } from "../guardrails/__tests__/helpers";

const state = vi.hoisted(() => ({
  orgLevel: 15,
  keys: [],
  revoke: vi.fn(),
  update: vi.fn(),
  sync: vi.fn(),
}));

// Keep the actual role hook, table, drawer and edit/revoke dialogs. All data
// and assets are synthetic; this suite must never need a network request.
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: state.orgLevel,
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
  useSyncApiKeys: () => ({ mutate: state.sync, isPending: false }),
  useRevokeApiKey: () => ({ mutate: state.revoke, isPending: false }),
  useRotateApiKey: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateApiKey: () => ({
    mutate: state.update,
    isPending: false,
    isError: false,
  }),
}));
vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: undefined, isError: false }),
}));
vi.mock("../analytics/hooks/useAnalyticsUsage", () => ({
  useAnalyticsUsage: () => ({ data: undefined, isError: false }),
}));

function phone(matchesNarrow) {
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches: matchesNarrow && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
}

beforeEach(() => {
  vi.clearAllMocks();
  state.orgLevel = 15;
  state.keys = ["First", "Second"].map((name) => ({
    id: `fixture-${name.toLowerCase()}`,
    name: `${name} key`,
    status: "active",
    owner: `${name} owner`,
    user: "peer-user",
    organization: "org-a",
    allowedModels: [],
    allowedProviders: [],
  }));
});

describe("API keys below 640px (G-4 stacked cards)", () => {
  it("renders one stacked card per key and no grid", () => {
    phone(true);
    render(<KeyManagementSection />);
    expect(screen.queryByTestId("ag-grid")).not.toBeInTheDocument();
    const cards = screen.getAllByTestId("stacked-row-card");
    expect(cards).toHaveLength(2);
    expect(within(cards[0]).getByText("First key")).toBeVisible();
    expect(within(cards[0]).getByText("Active")).toBeVisible();
    expect(
      within(cards[0]).getByRole("button", { name: "Actions for First key" }),
    ).toBeVisible();
  });

  it("opens the key detail when a card is clicked", async () => {
    phone(true);
    const user = userEvent.setup();
    render(<KeyManagementSection />);
    const cards = screen.getAllByTestId("stacked-row-card");
    await user.click(within(cards[1]).getByText("Second key"));
    expect(
      await screen.findByRole("heading", { name: "Second key" }),
    ).toBeVisible();
  });

  it("keeps the row menu reachable without opening the detail", async () => {
    phone(true);
    const user = userEvent.setup();
    render(<KeyManagementSection />);
    await user.click(
      screen.getByRole("button", { name: "Actions for First key" }),
    );
    expect(
      await screen.findByRole("menuitem", { name: "Revoke" }),
    ).toBeVisible();
    expect(
      screen.queryByRole("heading", { name: "First key" }),
    ).not.toBeInTheDocument();
  });

  it("keeps the grid at 640px and up", () => {
    phone(false);
    render(<KeyManagementSection />);
    expect(screen.getByTestId("ag-grid")).toBeInTheDocument();
    expect(screen.queryByTestId("stacked-row-card")).not.toBeInTheDocument();
  });
});
