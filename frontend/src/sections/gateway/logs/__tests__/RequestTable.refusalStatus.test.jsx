import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import RequestTable from "../RequestTable";
import { CATEGORY_LABELS } from "../enforcement";
import { statusOf } from "../logStatus";
import { mountedGrids } from "./fakeAgGrid";
import { CELL_PADDING_PX, REFUSAL_LINE_PX, columnOf } from "./gridFit";

// A request the gateway refused reads in the Status column as who refused
// it, in the words the drawer and the category filter use ("Blocked by your
// budget", "Rate limited by your gateway", "Denied"), with the HTTP status
// beside it as the secondary detail. A 429 without a category, and a
// provider's error, read by their status as before. On a phone the row's
// card shows the same.

vi.mock("ag-grid-react", () => import("./fakeAgGrid"));

const row = (id, fields) => ({
  id,
  request_id: `req-${id}`,
  model: "gpt-4o-mini",
  provider: "openai",
  is_error: true,
  latency_ms: 4,
  cost: "0",
  input_tokens: 0,
  output_tokens: 0,
  total_tokens: 0,
  started_at: "2026-11-20T10:00:00Z",
  metadata: null,
  ...fields,
});

const BUDGET = row("budget", {
  status_code: 429,
  error_code: "budget_exceeded",
  error_source: "gateway",
  error_category: "budget",
});
const RATE = row("rate", {
  status_code: 429,
  error_code: "rate_limit_exceeded",
  error_source: "gateway",
  error_category: "rate_limit",
});
const DENIED = row("denied", {
  model: "",
  provider: "mcp",
  status_code: 0,
  error_code: "tool_denied",
  error_source: "gateway",
  error_category: "denied",
  metadata: { mcp_tool: "support-tools__lookup_order", denied_by: "policy" },
});
const PLAIN_429 = row("plain", { status_code: 429 });
const PROVIDER = row("provider", {
  status_code: 502,
  error_source: "provider",
  error_category: "provider",
});

const mockState = vi.hoisted(() => ({
  data: undefined,
  isLoading: false,
  error: null,
  refetch: () => {},
}));
vi.mock("../hooks/useRequestLogs", () => ({ default: () => mockState }));

const props = () => ({
  filters: {},
  setFilter: vi.fn(),
  setFilters: vi.fn(),
  onSelectLog: vi.fn(),
  onClearFilters: vi.fn(),
});

const original = window.matchMedia;
function setNarrow(narrow) {
  window.matchMedia = vi.fn((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
}

beforeEach(() => {
  Object.assign(mockState, {
    data: {
      results: [BUDGET, RATE, DENIED, PLAIN_429, PROVIDER],
      count: 5,
    },
    isLoading: false,
    error: null,
  });
});
afterEach(() => {
  window.matchMedia = original;
});

const headerLabels = () =>
  within(screen.getByTestId("ag-grid"))
    .getAllByRole("columnheader")
    .map((th) => th.textContent);
const gridRows = () =>
  within(screen.getByTestId("ag-grid")).getAllByRole("row").slice(1);
const statusCell = (gridRow) =>
  gridRow.querySelectorAll("td")[headerLabels().indexOf("Status")];

describe("the Status column names who refused a request", () => {
  beforeEach(() => setNarrow(false));

  it("reads Budget exceeded, with the 429 as the secondary detail", () => {
    render(<RequestTable {...props()} />);
    const cell = statusCell(gridRows()[0]);
    expect(cell).toHaveTextContent(/^Budget exceeded 429$/);
    const label = within(cell).getByText("Budget exceeded");
    const code = within(cell).getByText("429");
    // The label comes first; the code is its own, quieter element.
    expect(
      label.compareDocumentPosition(code) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(label.contains(code)).toBe(false);
    expect(within(cell).getByTitle("Budget exceeded (HTTP 429)")).toBe(
      cell.querySelector("[title]"),
    );
  });

  it("reads Rate limited by your gateway, with the 429 beside it", () => {
    render(<RequestTable {...props()} />);
    const cell = statusCell(gridRows()[1]);
    expect(cell).toHaveTextContent(/^Rate limited by your gateway 429$/);
    expect(
      within(cell).getByText("Rate limited by your gateway"),
    ).toBeInTheDocument();
    expect(within(cell).getByText("429")).toBeInTheDocument();
  });

  it("reads Denied for a denied tool call, which has no HTTP status", () => {
    render(<RequestTable {...props()} />);
    const cell = statusCell(gridRows()[2]);
    expect(cell).toHaveTextContent(/^Denied by Gateway policy$/);
  });

  it("uses the filter's and the drawer's own words", () => {
    expect(statusOf(BUDGET).refusal).toBe("Budget exceeded");
    expect(statusOf(RATE).refusal).toBe(CATEGORY_LABELS.rate_limit);
    expect(statusOf(DENIED).refusal).toBe(
      `${CATEGORY_LABELS.denied} by Gateway policy`,
    );
    expect(statusOf(BUDGET).code).toBe("429");
    expect(statusOf(DENIED).code).toBe("");
  });

  it("keeps a 429 without a category and a provider's 502 as their status", () => {
    render(<RequestTable {...props()} />);
    const [, , , plain, provider] = gridRows();
    expect(statusCell(plain)).toHaveTextContent(/^429$/);
    expect(statusCell(provider)).toHaveTextContent(/^502$/);
    expect(statusOf(PLAIN_429).refusal).toBe("");
    expect(statusOf(PROVIDER).refusal).toBe("");
  });

  // Each label and its code wrap over at most two lines of the cell (the
  // row is 32 px, two 14 px lines), so the column's minimum holds the widest.
  it("holds each refusal label and its code over two lines at the column's minimum", () => {
    render(<RequestTable {...props()} />);
    const [grid] = mountedGrids();
    const status = columnOf(grid, "builtin:statusCode");
    const room = status.minWidth - CELL_PADDING_PX;
    const lines = [
      ["Blocked by your", "budget 429"],
      ["Rate limited by", "your gateway 429"],
      ["Denied by", "Gateway policy"],
      ["Denied by Run", "guard"],
      ["Denied by MCP", "registry"],
    ];
    for (const split of lines) {
      for (const line of split) {
        expect(REFUSAL_LINE_PX[line]).toBeLessThanOrEqual(room);
      }
    }
  });
});

describe("a refused request's card below 640px", () => {
  beforeEach(() => setNarrow(true));

  it("shows who refused it and the code on the card", () => {
    render(<RequestTable {...props()} />);
    const list = screen.getByRole("list", { name: /requests/i });
    const [budget, rate, denied, plain] = within(list).getAllByRole("listitem");
    expect(within(budget).getByText("Budget exceeded")).toBeVisible();
    expect(within(budget).getByText("429")).toBeVisible();
    expect(
      within(rate).getByText("Rate limited by your gateway"),
    ).toBeVisible();
    expect(within(denied).getByText("Denied by Gateway policy")).toBeVisible();
    expect(within(plain).getByText("429")).toBeVisible();
    expect(within(plain).queryByText(/Blocked|Rate limited/)).toBeNull();
  });
});
