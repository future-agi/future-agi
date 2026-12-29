import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { screen, userEvent } from "src/utils/test-utils";

import KeyManagementSection from "./KeyManagementSection";

// At 390 px a key card's ⋯ menu opened 60-70 px below its trigger, under the
// whole card and over the next one. It now opens right under the button that
// opened it, right edges aligned, for live keys and for revoked ones.
import { renderPage as render } from "../guardrails/__tests__/helpers";

const state = vi.hoisted(() => ({
  orgLevel: 15,
  keys: [],
  revoke: vi.fn(),
  update: vi.fn(),
  sync: vi.fn(),
}));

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
  state.keys = [
    ["First", "active"],
    ["Second", "revoked"],
  ].map(([name, status]) => ({
    id: `fixture-${name.toLowerCase()}`,
    name: `${name} key`,
    status,
    owner: `${name} owner`,
    user: "peer-user",
    organization: "org-a",
    allowedModels: [],
    allowedProviders: [],
  }));
});

const rect = (top, bottom) => ({
  top,
  bottom,
  left: 330,
  right: 362,
  width: 32,
  height: bottom - top,
  x: 330,
  y: top,
  toJSON: () => ({}),
});

async function menuTopFor(label) {
  const spy = vi
    .spyOn(Element.prototype, "getBoundingClientRect")
    .mockImplementation(function measure() {
      if (this.getAttribute?.("aria-label") === label) return rect(288, 320);
      if (this.getAttribute?.("data-testid") === "stacked-row-card")
        return rect(276, 388);
      return rect(0, 0);
    });
  try {
    await userEvent.click(screen.getByRole("button", { name: label }));
    const menu = await screen.findByRole("menu");
    return menu.closest(".MuiPaper-root").style.top;
  } finally {
    spy.mockRestore();
  }
}

describe("API keys card menu at 390", () => {
  it("opens a live key's menu right under its trigger, not under the whole card", async () => {
    phone(true);
    render(<KeyManagementSection />);
    expect(await menuTopFor("Actions for First key")).toBe("320px");
    expect(screen.getByRole("menuitem", { name: "Revoke" })).toBeVisible();
  });

  it("opens a revoked key's menu right under its trigger too", async () => {
    phone(true);
    render(<KeyManagementSection />);
    expect(await menuTopFor("Actions for Second key")).toBe("320px");
    expect(
      screen.getByRole("menuitem", { name: "View details" }),
    ).toBeVisible();
  });
});
