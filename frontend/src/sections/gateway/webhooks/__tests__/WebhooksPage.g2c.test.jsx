import React, { forwardRef } from "react";
import { HelmetProvider } from "react-helmet-async";
import { Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";

import WebhookManagementSection from "../WebhookManagementSection";
import { expectEventTimeColumn } from "../../components/__tests__/eventTimeColumn";
import {
  columnOf,
  gridBudget1440,
  minimumGridWidth,
} from "../../logs/__tests__/gridFit";

// The Created column shows an event time in the ruled shape, so a date from
// another year ("Oct 15, 2025, 03:05 PM") must show whole, not end in an
// ellipsis.

const grids = vi.hoisted(() => ({ list: [] }));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "" }),
}));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function MockGrid(props, _ref) {
    grids.list.push(props);
    return <div data-testid="ag-grid" />;
  }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("../../guardrails/hooks/useGuardrailsOff", () => ({
  useGuardrailsOff: () => false,
}));
vi.mock("../hooks/useWebhooks", () => ({
  useWebhooks: () => ({
    data: [
      {
        id: "wh-1",
        name: "Pager",
        url: "https://hooks.example.com/pager",
        events: ["budget.exceeded"],
        is_active: true,
        headers: {},
        created_at: "2025-10-15T15:05:00Z",
      },
    ],
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
  useCreateWebhook: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateWebhook: () => ({ mutate: vi.fn(), isPending: false }),
  useDeleteWebhook: () => ({ mutate: vi.fn(), isPending: false }),
  useTestWebhook: () => ({ mutate: vi.fn(), isPending: false }),
  useWebhookEvents: () => ({
    data: [],
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
  useRetryWebhookEvent: () => ({ mutate: vi.fn(), isPending: false }),
}));

function renderPage() {
  window.history.pushState({}, "", "/dashboard/gateway/webhooks");
  render(
    <HelmetProvider>
      <Routes>
        <Route
          path="/dashboard/gateway/webhooks"
          element={<WebhookManagementSection />}
        />
      </Routes>
    </HelmetProvider>,
  );
  return grids.list[grids.list.length - 1];
}

beforeEach(() => {
  grids.list = [];
  window.localStorage.clear();
});

describe("Webhooks Created column", () => {
  it("shows the whole ruled time", () => {
    expectEventTimeColumn(columnOf(renderPage(), "created_at"), "Created");
  });

  it("still fits every column at 1440 px", () => {
    expect(minimumGridWidth(renderPage())).toBeLessThanOrEqual(
      gridBudget1440(),
    );
  });
});
