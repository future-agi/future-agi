import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import RequestDetailDrawer from "../RequestDetailDrawer";
import RequestTable from "../RequestTable";

// Pin test (passes at base, no product change): an organization budget block
// shaped like the gateway contract fixture
// api_contracts/gateway/fixtures/log-entry-v2-budget-org-block.json
// (HTTP 429, error_code "org_budget_exceeded", error_category "budget",
// error_source "gateway", the same error_message and budget metadata), with
// error_type "insufficient_quota" as the gateway now answers budget blocks.
// It reads "Budget exceeded" in the logs list status cell and in the drawer.

vi.mock("ag-grid-react", () => import("./fakeAgGrid"));

const { state } = vi.hoisted(() => ({
  state: { detail: {}, table: { data: undefined } },
}));

vi.mock("../hooks/useRequestDetail", () => ({
  default: () => ({
    data: { result: state.detail },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

vi.mock("../hooks/useRequestLogs", () => ({
  default: () => ({
    data: state.table.data,
    isLoading: false,
    error: null,
    refetch: () => {},
  }),
}));

vi.mock("../../guardrails/FeedbackWidget", () => ({
  default: () => <div>Feedback widget</div>,
}));

const BUDGET_EXCEEDED_LOG = {
  id: "log-budget-exceeded-1",
  request_id: "req-budget-exceeded-1",
  model: "gpt-4o-mini",
  provider: "openai",
  status_code: 429,
  is_error: true,
  error_source: "gateway",
  error_category: "budget",
  error_code: "org_budget_exceeded",
  error_type: "insufficient_quota",
  error_message:
    "Budget exceeded for org. Raise the limit in Gateway > Budgets or wait for the period to reset. org budget exceeded: spent $1.00 of $0.000001 monthly limit. The budget is exhausted until it resets at 2026-11-01T00:00:00Z or is raised.",
  latency_ms: 4,
  input_tokens: 0,
  output_tokens: 0,
  total_tokens: 0,
  cost: "0.000000",
  attempt_count: 0,
  started_at: "2026-11-20T10:02:00Z",
  metadata: {
    budget_action: "block",
    budget_exceeded_level: "org",
    budget_period: "monthly",
    budget_period_start: "2026-10-01T00:00:00Z",
    org_budget_blocked: "true",
    org_budget_remaining: "0.00",
  },
  attempts: [],
};

describe("Gateway budget block row in Logs", () => {
  beforeEach(() => {
    state.table.data = { results: [BUDGET_EXCEEDED_LOG], count: 1 };
    state.detail = BUDGET_EXCEEDED_LOG;
  });

  it("reads Budget exceeded and never rate limit in the logs list and request drawer", () => {
    const table = render(
      <RequestTable
        filters={{}}
        setFilter={vi.fn()}
        setFilters={vi.fn()}
        onSelectLog={vi.fn()}
        onClearFilters={vi.fn()}
      />,
    );

    const grid = within(screen.getByTestId("ag-grid"));
    const headers = grid.getAllByRole("columnheader").map((h) => h.textContent);
    const statusIndex = headers.indexOf("Status");
    const dataRow = grid.getAllByRole("row")[1];
    const statusCell = dataRow.querySelectorAll("td")[statusIndex];

    expect(statusCell).toHaveTextContent(/^Budget exceeded 429$/);
    expect(within(statusCell).getByText("Budget exceeded")).toBeInTheDocument();
    expect(within(statusCell).getByText("429")).toBeInTheDocument();
    expect(dataRow.textContent).not.toMatch(/rate limit|throttl/i);
    expect(dataRow.textContent).not.toContain("Provider error");

    table.unmount();

    render(
      <RequestDetailDrawer
        open
        logId={BUDGET_EXCEEDED_LOG.id}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByTestId("error-source")).toHaveTextContent(
      /^Budget exceeded$/,
    );
    expect(screen.getAllByText("Budget exceeded")).toHaveLength(1);
    expect(screen.getByLabelText("Error code")).toHaveTextContent(
      /^org_budget_exceeded$/,
    );
    expect(screen.getByRole("alert")).toHaveTextContent(
      BUDGET_EXCEEDED_LOG.error_message,
    );
    expect(document.body.textContent).not.toMatch(/rate limit|throttl/i);
    expect(document.body.textContent).not.toContain("Provider error");
  });
});
