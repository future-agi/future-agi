import React from "react";
import PropTypes from "prop-types";
import { HelmetProvider } from "react-helmet-async";
import { describe, it, expect, vi, afterEach, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { render, screen } from "src/utils/test-utils";
import axiosInstance from "src/utils/axios";
import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";

import BudgetRBACSection from "./BudgetRBACSection";
import { lastGrid } from "../providers/__tests__/grid-mock";
import {
  ADMIN_LEVELS,
  NOT_ADMIN_LEVELS,
  expectAdminOnly,
  expectEditable,
} from "../testing/adminOnly";

// The gateway admin role check (useGatewayAdmin): setting and removing a budget is
// Owner or Admin only. The cases below run as an Admin unless one says
// otherwise.
let mockOrgLevel = 8;
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: mockOrgLevel }),
}));

vi.mock(
  "ag-grid-react",
  async () => await import("../providers/__tests__/grid-mock"),
);

vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "default",
    isLoading: false,
  }),
}));

vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    isLoading: false,
    data: {
      budgets: {
        hard_limit: {
          limit: 1000,
          spent: 125,
          alertThreshold: 75,
          onExceed: "block",
        },
      },
      auth: { enabled: true },
      rbac: {},
    },
  }),
  useRemoveBudget: () => ({ mutate: vi.fn(), isPending: false }),
  useSetBudget: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));

// The bar reads the period's spend from the request logs (R7-BUDGET NG-32),
// never the stored "spent" above.
vi.mock("./hooks/useBudgetSpend", () => ({
  useBudgetSpend: () => ({
    data: { monthly: { total_spend: 125, per_user: {}, per_key: {} } },
    isLoading: false,
    isError: false,
  }),
}));

vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({
    data: {
      total_cost: { value: 50 },
      total_requests: { value: 10 },
    },
  }),
}));

const renderPage = () =>
  render(
    <HelmetProvider>
      <BudgetRBACSection />
    </HelmetProvider>,
  );
const SAVED = new Date(2026, 9, 21, 8, 0, 0); // Oct 21 2026, 08:00 local

describe("Budgets saved time (G2)", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 10, 22, 15, 0, 0));
  });
  afterEach(() => vi.useRealTimers());

  it("reads the save time as a ruled <time> in the viewer's zone, titled with the full timestamp", () => {
    renderPage();
    const SavedCell = lastGrid.props.columnDefs.find(
      (col) => col.field === "savedAtMs",
    )?.cellRenderer;
    expect(SavedCell).toBeTruthy();
    const { container } = render(
      <SavedCell data={{ group: "org", savedAtMs: SAVED.getTime() }} />,
    );
    const time = container.querySelector("time");
    expect(time).not.toBeNull();
    expect(time).toHaveAttribute("dateTime", SAVED.toISOString());
    expect(time).toHaveTextContent("Oct 21, 08:00 AM");
    expect(time.getAttribute("title")).toMatch(/Oct 21, 2026, 08:00:00 AM/);
    expect(container).not.toHaveTextContent(/UTC|\d{4}-\d{2}-\d{2}T/);
  });
});
