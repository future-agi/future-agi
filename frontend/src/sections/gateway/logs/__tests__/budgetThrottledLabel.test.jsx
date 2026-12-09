import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import RequestDetailDrawer from "../RequestDetailDrawer";
import RequestTable from "../RequestTable";
import { statusOf } from "../logStatus";
import { errorSourceLabel } from "../errorSource";
import { categoryLabel } from "../enforcement";

// The gateway records a budget throttle (429 budget_throttled, with
// Retry-After) under the category "budget", as it does a budget block. The
// row's label follows its code: a budget block reads "Budget exceeded", a
// throttle reads "Budget throttled". The category filter names the whole
// category, so it must not say "exceeded" for the throttle it also holds.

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

const row = (id, over) => ({
  id,
  request_id: `req-${id}`,
  model: "gpt-4o-mini",
  provider: "openai",
  status_code: 429,
  is_error: true,
  error_source: "gateway",
  latency_ms: 4,
  input_tokens: 0,
  output_tokens: 0,
  total_tokens: 0,
  cost: "0.000000",
  started_at: "2026-11-11T10:02:00Z",
  metadata: {},
  attempts: [],
  ...over,
});

const EXCEEDED = row("exceeded", {
  error_code: "budget_exceeded",
  error_type: "insufficient_quota",
  error_category: "budget",
  error_message: "Budget exceeded for key",
});
const ORG_EXCEEDED = row("org", {
  error_code: "org_budget_exceeded",
  error_type: "insufficient_quota",
  error_category: "budget",
  error_message: "Budget exceeded for org",
});
const THROTTLED = row("throttled", {
  error_code: "budget_throttled",
  error_type: "rate_limit_error",
  error_category: "budget",
  error_message: "Request refused by the throttle",
});

describe("a row's refusal label follows its code", () => {
  it.each([
    ["budget_exceeded", EXCEEDED],
    ["org_budget_exceeded", ORG_EXCEEDED],
  ])("%s reads Budget exceeded", (_c, log) => {
    expect(statusOf(log).refusal).toBe("Budget exceeded");
    expect(errorSourceLabel(log)).toBe("Budget exceeded");
  });

  it("budget_throttled in the budget category reads Budget throttled", () => {
    expect(statusOf(THROTTLED).refusal).toBe("Budget throttled");
    expect(statusOf(THROTTLED).code).toBe("429");
    expect(errorSourceLabel(THROTTLED)).toBe("Budget throttled");
  });

  it("the category filter does not call the throttle exceeded", () => {
    expect(categoryLabel("budget")).not.toMatch(/exceeded/i);
  });
});

describe("the table and the drawer", () => {
  beforeEach(() => {
    state.table.data = { results: [EXCEEDED, THROTTLED], count: 2 };
  });

  it("the Status column reads each row by its code", () => {
    render(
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
    const at = headers.indexOf("Status");
    const rows = grid.getAllByRole("row").slice(1);
    expect(rows[0].querySelectorAll("td")[at]).toHaveTextContent(
      /^Budget exceeded 429$/,
    );
    expect(rows[1].querySelectorAll("td")[at]).toHaveTextContent(
      /^Budget throttled 429$/,
    );
  });

  it("the drawer names a throttle Budget throttled", () => {
    state.detail = THROTTLED;
    render(<RequestDetailDrawer open logId="r1" onClose={vi.fn()} />);
    expect(screen.getByTestId("error-source")).toHaveTextContent(
      /^Budget throttled$/,
    );
  });

  it("the drawer names a budget block Budget exceeded", () => {
    state.detail = EXCEEDED;
    render(<RequestDetailDrawer open logId="r1" onClose={vi.fn()} />);
    expect(screen.getByTestId("error-source")).toHaveTextContent(
      /^Budget exceeded$/,
    );
  });
});
