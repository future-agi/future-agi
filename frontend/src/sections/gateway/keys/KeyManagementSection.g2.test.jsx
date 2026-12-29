import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createTheme } from "@mui/material/styles";
import { screen, userEvent, waitFor, within } from "src/utils/test-utils";
import { palette } from "src/theme/palette";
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

const local = (y, m, d, h, mi, s = 0) =>
  new Date(y, m - 1, d, h, mi, s).toISOString();
const NOW = new Date(2026, 10, 22, 10, 0, 0); // Nov 22 2026, 10:00 local

beforeEach(() => {
  vi.clearAllMocks();
  state.orgLevel = 15;
  state.keys = [
    {
      id: "fixture-timed",
      name: "Timed key",
      status: "active",
      owner: "Owner",
      user: "peer-user",
      organization: "org-a",
      allowedModels: [],
      allowedProviders: [],
      created_at: local(2026, 11, 20, 10, 0, 12),
      last_used_at: local(2026, 11, 22, 6, 41, 5),
      expires_at: local(2025, 12, 31, 23, 59, 0),
    },
    {
      id: "fixture-never",
      name: "Never key",
      status: "revoked",
      owner: "Other",
      user: "peer-user",
      organization: "org-a",
      allowedModels: [],
      allowedProviders: [],
      created_at: local(2026, 11, 22, 6, 41, 5),
      last_used_at: null,
      expires_at: null,
    },
  ];
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
});

afterEach(() => vi.useRealTimers());

const ISO = /\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/;

describe("API keys empty list (D2)", () => {
  beforeEach(() => {
    state.keys = [];
  });

  it("shows exactly one Create key button, in the empty tile", () => {
    render(<KeyManagementSection />);
    const buttons = screen.getAllByRole("button", { name: "Create key" });
    expect(buttons).toHaveLength(1);
    expect(screen.queryByRole("button", { name: /first key/i })).toBeNull();
    // title -> text stack -> icon/text stack -> the tile holding the action
    const tile = screen.getByText("No gateway keys yet").closest("div");
    expect(
      within(tile.parentElement.parentElement.parentElement).getByRole(
        "button",
        { name: "Create key" },
      ),
    ).toBe(buttons[0]);
    expect(buttons[0]).toHaveClass("MuiButton-contained");
  });

  it("shows the header Create key again once keys exist", () => {
    state.keys = [{ id: "k1", name: "One", status: "active", owner: "o" }];
    render(<KeyManagementSection />);
    expect(screen.getAllByRole("button", { name: "Create key" })).toHaveLength(
      1,
    );
    expect(screen.queryByText("No gateway keys yet")).toBeNull();
  });

  it("offers no create action anywhere when the user cannot create", () => {
    state.orgLevel = null;
    render(<KeyManagementSection />);
    expect(screen.getByText("No gateway keys yet")).toBeVisible();
    expect(screen.queryByRole("button", { name: /create/i })).toBeNull();
  });
});

describe("API keys Status filter", () => {
  it("is a SegmentedFilter group of toggle buttons with aria-pressed", async () => {
    const user = userEvent.setup();
    render(<KeyManagementSection />);
    const group = screen.getByRole("group", { name: "Status" });
    expect(group).toHaveClass("MuiToggleButtonGroup-root");
    const labels = within(group)
      .getAllByRole("button")
      .map((b) => b.textContent);
    expect(labels).toEqual([
      "All",
      "Active",
      "Pending",
      "Failed",
      "Revoked",
      "Expired",
    ]);
    expect(within(group).getByRole("button", { name: "All" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    await user.click(within(group).getByRole("button", { name: "Revoked" }));
    expect(
      within(group).getByRole("button", { name: "Revoked" }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(within(group).getByRole("button", { name: "All" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    expect(screen.queryByText("Timed key")).toBeNull();
    expect(screen.getByText("Never key")).toBeVisible();
  });
});

describe("API keys time cells", () => {
  const cell = (rowName, col) => {
    const row = screen.getByText(rowName).closest("tr");
    const idx = [...row.closest("table").querySelectorAll("th")].findIndex(
      (th) => th.textContent === col,
    );
    return row.querySelectorAll("td")[idx];
  };

  it("renders Created, Last used and Expires in <time> with the ruled format", () => {
    render(<KeyManagementSection />);
    const created = cell("Timed key", "Created").querySelector("time");
    expect(created).toHaveTextContent("Nov 20, 10:00 AM");
    expect(created).toHaveAttribute("dateTime", state.keys[0].created_at);
    expect(created.getAttribute("title")).toMatch(/Nov 20, 2026, 10:00:12 AM/);
    const used = cell("Timed key", "Last used").querySelector("time");
    expect(used).toHaveTextContent("06:41 AM");
    const expires = cell("Timed key", "Expires").querySelector("time");
    expect(expires).toHaveTextContent("Dec 31, 2025, 11:59 PM");
    expect(
      cell("Never key", "Created").querySelector("time"),
    ).toHaveTextContent("06:41 AM");
  });

  it("keeps Never for a key never used or without expiry, and no raw ISO or relative age", () => {
    const { container } = render(<KeyManagementSection />);
    expect(cell("Never key", "Last used")).toHaveTextContent("Never");
    expect(cell("Never key", "Expires")).toHaveTextContent("Never");
    expect(cell("Never key", "Expires").querySelector("time")).toBeNull();
    expect(container.textContent).not.toMatch(ISO);
    expect(cell("Timed key", "Last used")).not.toHaveTextContent(/ago/);
  });
});
