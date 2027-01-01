import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { screen, userEvent, within } from "src/utils/test-utils";

import KeyManagementSection from "./KeyManagementSection";
import { renderPage as render } from "../guardrails/__tests__/helpers";

const state = vi.hoisted(() => ({
  keys: [
    {
      id: "a",
      name: "",
      keyPrefix: "sk-agentcc-2e8b…7f30",
      status: "active",
      user: "me",
      organization: "org-a",
    },
    {
      id: "b",
      name: "  ",
      keyPrefix: "sk-agentcc-6d1c…a1b9",
      status: "revoked",
    },
    {
      id: "c",
      name: "prod-backend",
      keyPrefix: "sk-agentcc-1111…2222",
      status: "active",
    },
  ],
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: 15,
    currentOrganizationId: "org-a",
    isReady: true,
  }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "me" } }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock(
  "ag-grid-react",
  async () => await import("../providers/__tests__/grid-mock"),
);
vi.mock("../providers/ui/CreditBalanceChip", () => ({ default: () => null }));
vi.mock("react-apexcharts", () => ({ default: () => null }));
vi.mock("./CreateKeyDialog", () => ({ default: () => null }));
vi.mock("./EditKeyDialog", () => ({ default: () => null }));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "fixture-gateway" }),
}));
vi.mock("./hooks/useApiKeys", () => ({
  useApiKeys: () => ({ data: state.keys, isLoading: false, isError: false }),
  useApiKeyLimits: () => ({ data: undefined, refetch: vi.fn() }),
  useApiKeyDetail: () => ({ data: undefined, isLoading: false }),
  useSyncApiKeys: () => ({ mutate: vi.fn(), isPending: false }),
  useRevokeApiKey: () => ({ mutate: vi.fn(), isPending: false }),
  useRotateApiKey: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: undefined, isError: false }),
}));
vi.mock("../analytics/hooks/useAnalyticsUsage", () => ({
  useAnalyticsUsage: () => ({ data: undefined, isError: false }),
}));

const realMatchMedia = window.matchMedia;
function viewport(phone) {
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches: phone && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
}

beforeEach(() => viewport(false));
afterEach(() => {
  window.matchMedia = realMatchMedia;
});

describe("API keys without a name", () => {
  it("label the Name cell Unnamed key with a name button that says which key it opens", () => {
    render(<KeyManagementSection />);
    const first = screen.getByRole("button", {
      name: "View details for Unnamed key sk-agentcc-2e8b…7f30",
    });
    expect(first).toHaveTextContent("Unnamed key");
    expect(
      screen.getByRole("button", {
        name: "View details for Unnamed key sk-agentcc-6d1c…a1b9",
      }),
    ).toHaveTextContent("Unnamed key");
    // A named key keeps its own name.
    expect(
      screen.getByRole("button", { name: "View details for prod-backend" }),
    ).toHaveTextContent("prod-backend");
    expect(
      screen.getByRole("button", {
        name: "Actions for Unnamed key sk-agentcc-2e8b…7f30",
      }),
    ).toBeInTheDocument();
  });

  it("title the card Unnamed key below 640px", () => {
    viewport(true);
    render(<KeyManagementSection />);
    const cards = screen.getAllByTestId("stacked-row-card");
    expect(cards[0]).toHaveTextContent(/^Unnamed key/);
    expect(within(cards[0]).getByText("Unnamed key")).toBeVisible();
    expect(cards.at(-1)).toHaveTextContent(/^Unnamed key/);
  });

  it("name the key in the revoke confirm as Unnamed key and its prefix", async () => {
    const user = userEvent.setup();
    render(<KeyManagementSection />);
    await user.click(
      screen.getByRole("button", {
        name: "Actions for Unnamed key sk-agentcc-2e8b…7f30",
      }),
    );
    await user.click(screen.getByRole("menuitem", { name: "Revoke" }));
    expect(
      await screen.findByRole("dialog", {
        name: "Revoke Unnamed key sk-agentcc-2e8b…7f30?",
      }),
    ).toBeInTheDocument();
  });
});
