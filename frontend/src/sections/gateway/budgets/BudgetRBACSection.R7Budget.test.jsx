import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { Link, Route, Routes } from "react-router-dom";
import OrgConfigSection from "../settings/OrgConfigSection";
import { HelmetProvider } from "react-helmet-async";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import BudgetRBACSection from "./BudgetRBACSection";
import { lastGrid } from "../providers/__tests__/grid-mock";

// The spent / limit pair is now one span per amount (so it can wrap at the
// separator and neither amount is cut), no longer one text node; this matches
// the element that shows the whole pair as its text.
const amountsPair = (pair) => (_, el) =>
  el.getAttribute("title") === pair && el.textContent === pair;

// R7-BUDGET: the Budgets page shows each level's real spend for its period
// (NG-32), shows and edits the budgets switch the gateway reads (NG-02, one
// state with Org Config > Budgets) and says when this gateway does not
// enforce budgets. The page is one view on the gateway grid
// (drawn here as a table by the grid stand-in); the Roles & Access tab and
// its "Auth Enabled" line are gone with the tabs.
vi.mock(
  "ag-grid-react",
  async () => await import("../providers/__tests__/grid-mock"),
);

// The budgets switch is Owner or Admin only (useGatewayAdmin); these cases
// act as an Admin.
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: mockOrgLevel,
    currentOrganizationId: "org-1",
  }),
}));

let mockOrgLevel = 8;
let mockConfig;
const mockPatch = vi.fn();
const mockSetBudget = vi.fn(() => new Promise(() => {}));
vi.mock("../providers/hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({
    data: { ...mockConfig, organization: "org-1" },
    isLoading: false,
  }),
  useCreateOrgConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../hooks/useConfigPatch", async (orig) => ({
  ...(await orig()),
  useConfigPatch: () => ({ mutate: mockPatch, isPending: false }),
}));
vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));
// Admission caps and history are separate journeys; use the real org editor and Budgets tab.
vi.mock("./admission/AdmissionCapEditor", () => ({ default: () => null }));
vi.mock("../settings/ConfigHistoryDrawer", () => ({ default: () => null }));
let mockSpend;
const mockUpdate = vi.fn();
const mockSpendCalls = [];

vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default", isLoading: false }),
}));

vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ isLoading: false, data: mockConfig }),
  useRemoveBudget: () => ({ mutate: vi.fn(), isPending: false }),
  useSetBudget: () => ({ mutateAsync: mockSetBudget }),
  useProviderHealth: () => ({ data: { providers: [] } }),
  useUpdateConfig: () => ({ mutate: mockUpdate, isPending: false }),
}));

vi.mock("@tanstack/react-query", async (orig) => ({
  ...(await orig()),
  useQueryClient: () => ({
    invalidateQueries: vi.fn(),
    getQueryData: vi.fn(),
  }),
}));

vi.mock("./hooks/useBudgetSpend", () => ({
  useBudgetSpend: (periods) => {
    mockSpendCalls.push(periods);
    return { data: mockSpend, isLoading: false, isError: false };
  },
}));

vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({
    data: { total_cost: { value: 50 }, total_requests: { value: 10 } },
  }),
}));

const T1 = "2026-10-21T08:00:00.000Z";
const T2 = "2026-10-21T09:00:00.000Z";

function renderTab(path = "/dashboard/gateway/budgets") {
  window.history.pushState({}, "", path);
  return render(
    <HelmetProvider>
      <Routes>
        <Route
          path="/dashboard/gateway/settings"
          element={
            <>
              <OrgConfigSection />
              <Link to="/dashboard/gateway/budgets?org=org-1&gateway=default">
                Return to budgets
              </Link>
            </>
          }
        />
        <Route
          path="/dashboard/gateway/budgets"
          element={<BudgetRBACSection />}
        />
        <Route
          path="/dashboard/gateway/budgets/:tab"
          element={<BudgetRBACSection />}
        />
      </Routes>
    </HelmetProvider>,
  );
}

describe("BudgetRBACSection (R7-BUDGET)", () => {
  beforeEach(() => {
    mockUpdate.mockClear();
    mockSetBudget.mockClear();
    mockOrgLevel = 8;
    mockPatch.mockReset().mockImplementation(({ patch }, options) => {
      mockConfig = {
        ...mockConfig,
        budgets: { ...mockConfig.budgets, ...patch.budgets },
      };
      options.onSuccess({ gateway_synced: true });
    });
    mockSpendCalls.length = 0;
    mockSpend = {
      monthly: { total_spend: 40, per_user: {}, per_key: {} },
      daily: { total_spend: 3, per_user: {}, per_key: {} },
    };
    mockConfig = {
      budgets: {
        org_limit: { limit: 100, on_exceed: "block", saved_at: T1 },
      },
      org_sections_enforced: ["budgets"],
    };
  });

  it.each(["Open in Org config", "Edit in Org config"])(
    "%s opens the real editor on Budgets without losing org or gateway",
    async (link) => {
      const user = userEvent.setup({ pointerEventsCheck: 0 });
      mockConfig.budgets.teams = { eng: { limit: 25 } };
      renderTab("/dashboard/gateway/budgets?org=org-1&gateway=default");
      await user.click(screen.getByRole("link", { name: link }));
      expect(new URLSearchParams(window.location.search).get("org")).toBe(
        "org-1",
      );
      expect(new URLSearchParams(window.location.search).get("gateway")).toBe(
        "default",
      );
      expect(new URLSearchParams(window.location.search).get("section")).toBe(
        "budgets",
      );
      expect(screen.getByRole("tab", { name: "Budgets" })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      expect(screen.getByLabelText("Budget period")).toHaveTextContent(
        "Monthly",
      );
      expect(mockPatch).not.toHaveBeenCalled();
    },
  );

  it("the empty page offers scope setup directly", async () => {
    mockConfig.budgets = {};
    const user = userEvent.setup({ pointerEventsCheck: 0 });
    renderTab();
    await user.click(screen.getByRole("link", { name: "Open in Org config" }));
    expect(screen.getByRole("tab", { name: "Budgets" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });

  it("a mocked existing save updates daily spend and period after returning", async () => {
    const user = userEvent.setup({ pointerEventsCheck: 0 });
    renderTab("/dashboard/gateway/budgets?org=org-1&gateway=default");
    await user.click(screen.getByRole("link", { name: "Open in Org config" }));
    await user.click(screen.getByLabelText("Budget period"));
    await user.click(screen.getByRole("option", { name: "Daily" }));
    await user.click(screen.getByRole("button", { name: "Save and activate" }));
    expect(mockPatch).toHaveBeenCalledTimes(1);
    expect(mockPatch.mock.calls[0][0]).toMatchObject({
      gatewayId: "default",
      patch: { budgets: { org_period: "daily" } },
    });
    expect(mockPatch.mock.calls[0][0].patch.budgets).not.toHaveProperty(
      "org_limit",
    );
    await user.click(
      await screen.findByRole("link", { name: "Return to budgets" }),
    );
    expect(screen.getByText("Daily")).toBeInTheDocument();
    expect(
      screen.getByText(amountsPair("$3.00 / $100.00")),
    ).toBeInTheDocument();
    expect(mockSpendCalls.at(-1)).toEqual(["daily"]);
  });

  it("scoped budget readers open a read-only editor and cannot save", async () => {
    mockOrgLevel = 1;
    mockConfig.budgets.teams = { eng: { limit: 25 } };
    const user = userEvent.setup({ pointerEventsCheck: 0 });
    renderTab();
    expect(screen.getByRole("button", { name: "Set budget" })).toBeDisabled();
    expect(
      screen.queryByRole("link", { name: "Edit in Org config" }),
    ).not.toBeInTheDocument();
    await user.click(screen.getByRole("link", { name: "View in Org config" }));
    expect(screen.getByRole("tab", { name: "Budgets" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    const dialog = screen.getByRole("dialog", {
      name: "View organization config",
    });
    expect(
      within(dialog).queryByRole("button", { name: "Save and activate" }),
    ).not.toBeInTheDocument();
    expect(
      within(dialog).getByRole("checkbox", { name: "Enable per-org budgets" }),
    ).toBeDisabled();
    await user.click(within(dialog).getByText("Close", { selector: "button" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(mockPatch).not.toHaveBeenCalled();
  });

  it("passes the effective blocking entry into the alternate budget preview", async () => {
    const user = userEvent.setup({ pointerEventsCheck: 0 });
    renderTab();
    await user.click(screen.getByRole("button", { name: "Set budget" }));
    await user.click(screen.getByLabelText(/Budget level(?!s)/));
    await user.click(screen.getByRole("option", { name: "Hard limit" }));
    await user.click(screen.getByLabelText(/When limit is exceeded/));
    await user.click(screen.getByRole("option", { name: /^Warn/ }));
    await user.type(screen.getByLabelText(/Limit \(\$\)/), "25");
    expect(
      screen.getByText(/replaces the Organization budget.*Block/i),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Budget preview")).toHaveTextContent(
      /allows requests.*logs warnings/i,
    );
    expect(mockSetBudget).not.toHaveBeenCalled();
  });

  it.each(["warn_threshold", "warnThreshold"])(
    "keeps the stored alert percentage when editing just the limit (%s)",
    async (field) => {
      const user = userEvent.setup({ pointerEventsCheck: 0 });
      mockConfig.budgets = { org_limit: 100, [field]: 0.5 };
      renderTab();
      await user.click(
        screen.getByRole("button", { name: "Actions for budget org_limit" }),
      );
      await user.click(
        screen.getByRole("menuitem", { name: "Edit budget org_limit" }),
      );
      const dialog = screen.getByRole("dialog", { name: "Edit budget" });
      const draft = within(dialog);
      expect(
        draft.getByRole("spinbutton", { name: "Alert threshold (%)" }),
      ).toHaveValue(50);
      fireEvent.change(draft.getByRole("spinbutton", { name: "Limit ($)" }), {
        target: { value: "120" },
      });
      await user.click(draft.getByRole("button", { name: "Save" }));
      expect(mockSetBudget.mock.calls[0][0].config).toMatchObject({
        limit: 120,
        alert_threshold: 50,
      });
    },
  );

  it("each org-level bar shows the period's real spend", () => {
    renderTab();
    expect(
      screen.getByText(amountsPair("$40.00 / $100.00")),
    ).toBeInTheDocument();
    expect(mockSpendCalls.at(-1)).toEqual(["monthly"]);
  });

  it("a level's own period reads that period's spend", () => {
    mockConfig.budgets = {
      org_limit: 100,
      org_period: "daily",
      enabled: true,
    };
    renderTab();
    expect(
      screen.getByText(amountsPair("$3.00 / $100.00")),
    ).toBeInTheDocument();
    expect(mockSpendCalls.at(-1)).toEqual(["daily"]);
  });

  it("never shows a stored 'spent' nothing writes", () => {
    mockConfig.budgets = {
      org_limit: { limit: 100, spent: 999, on_exceed: "warn", saved_at: T1 },
    };
    renderTab();
    expect(
      screen.queryByText(amountsPair("$999.00 / $100.00")),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText(amountsPair("$40.00 / $100.00")),
    ).toBeInTheDocument();
  });

  it("says which org-level budget is in force when both are set", () => {
    mockConfig.budgets = {
      org_limit: { limit: 100, on_exceed: "warn", saved_at: T1 },
      hard_limit: {
        limit: 50,
        on_exceed: "block",
        saved_at: T2,
        in_force: true,
      },
    };
    renderTab();
    const orgRow = screen.getByTestId("budget-row-org_limit");
    expect(
      within(orgRow).getByText(/Not in force: the later Hard limit save is/i),
    ).toBeInTheDocument();
    const hardRow = screen.getByTestId("budget-row-hard_limit");
    expect(
      within(hardRow).queryByText(/Not in force/i),
    ).not.toBeInTheDocument();
  });

  it("says a Hard limit saved before the server marked saves is not enforced", () => {
    mockConfig.budgets = {
      org_limit: { limit: 100, on_exceed: "warn", saved_at: T1 },
      hard_limit: { limit: 50, on_exceed: "block", saved_at: T2 },
    };
    renderTab();
    const hardRow = screen.getByTestId("budget-row-hard_limit");
    expect(
      within(hardRow).getByText(
        "Not in force: the Organization budget is enforced instead. Save it again to enforce this one.",
      ),
    ).toBeInTheDocument();
    const orgRow = screen.getByTestId("budget-row-org_limit");
    expect(within(orgRow).queryByText(/Not in force/i)).not.toBeInTheDocument();
  });

  it("team, user, key and tag budgets are listed per entry, not as one 'teams' bar", () => {
    mockConfig.budgets = {
      enabled: true,
      teams: { eng: { limit: 25, period: "weekly" } },
      users: { alice: { limit: 5 } },
    };
    renderTab();
    expect(screen.queryByText("teams")).not.toBeInTheDocument();
    expect(screen.getByText("Team eng")).toBeInTheDocument();
    expect(screen.getByText("User alice")).toBeInTheDocument();
    expect(
      screen.getAllByText(/is counted by the gateway/i).length,
    ).toBeGreaterThan(0);
  });

  it("the budgets switch reads on when a level is set and the org never chose", () => {
    renderTab();
    const sw = screen.getByRole("checkbox", { name: /Enforce budgets/i });
    expect(sw).toBeChecked();
  });

  it("an explicit off reads off and says levels are not enforced", () => {
    mockConfig.budgets = { ...mockConfig.budgets, enabled: false };
    renderTab();
    expect(
      screen.getByRole("checkbox", { name: /Enforce budgets/i }),
    ).not.toBeChecked();
    expect(
      screen.getByText(/Budgets are off for this organization/i),
    ).toBeInTheDocument();
  });

  it("the switch writes budgets.enabled through update-config", async () => {
    const user = userEvent.setup({ pointerEventsCheck: 0 });
    renderTab();
    await user.click(
      screen.getByRole("checkbox", { name: /Enforce budgets/i }),
    );
    expect(mockUpdate).toHaveBeenCalledTimes(1);
    expect(mockUpdate.mock.calls[0][0]).toEqual({
      gatewayId: "default",
      config: { budgets: { enabled: false } },
    });
  });

  it("says when this gateway does not enforce budgets", () => {
    mockConfig.org_sections_enforced = ["cache"];
    renderTab();
    expect(
      screen.getByText(/Not enforced on this gateway/i),
    ).toBeInTheDocument();
  });

  it("says enforcement is unknown when the gateway does not report it", () => {
    delete mockConfig.org_sections_enforced;
    renderTab();
    expect(screen.getByText(/Enforcement unknown/i)).toBeInTheDocument();
    expect(
      screen.queryByText(/Not enforced on this gateway/i),
    ).not.toBeInTheDocument();
  });

  it("claims nothing when the gateway enforces budgets", () => {
    renderTab();
    expect(
      screen.queryByText(/Not enforced on this gateway/i),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/Enforcement unknown/i)).not.toBeInTheDocument();
  });

  it("refreshes the label column on row data updates so Not in force updates right after Save", () => {
    mockConfig.budgets = {
      org_limit: { limit: 100, on_exceed: "warn", saved_at: T1 },
      hard_limit: { limit: 50, on_exceed: "block", saved_at: T2 },
    };
    renderTab();
    const resetRowHeights = vi.fn();
    const refreshCells = vi.fn();
    lastGrid.props.onRowDataUpdated({
      api: { resetRowHeights, refreshCells },
    });
    expect(resetRowHeights).toHaveBeenCalledTimes(1);
    expect(refreshCells).toHaveBeenCalledWith({
      force: true,
      columns: ["label"],
    });
  });

  it("displays the matched key name when a key budget is stored under its gateway key ID", () => {
    mockConfig.budgets = {
      enabled: true,
      keys: { "gk-prod-1": { limit: 25, hard: true } },
    };
    mockConfig.budget_key_matches = {
      "gk-prod-1": {
        matched: true,
        key_id: "uuid-1",
        gateway_key_id: "gk-prod-1",
        key_name: "Production Key",
      },
    };
    renderTab();
    expect(screen.getByText("Key Production Key")).toBeInTheDocument();
  });
});
