import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import RequestTable from "../RequestTable";

// A denied MCP tool call has its own row in the Logs: a "Denied" chip in the
// status cell and, since such a row has no model, the MCP tool it refused in
// the model cell. On a phone the row's card shows the same. A 429 without a
// category reads as before.

vi.mock("ag-grid-react", () => import("./fakeAgGrid"));

const TOOL = "support-tools__lookup_order";
const FAKE_SECRET = "sk-live-FAKE0000000000000000secret";

const DENIED = {
  id: "denied-row",
  request_id: "mcp_evt_01",
  model: "",
  provider: "mcp",
  status_code: 0,
  is_error: true,
  error_code: "agent_run_stopped",
  error_source: "gateway",
  error_category: "denied",
  error_message: `Bearer ${FAKE_SECRET}`,
  latency_ms: 3,
  cost: "0",
  input_tokens: 0,
  output_tokens: 0,
  total_tokens: 0,
  started_at: "2026-11-20T10:01:00Z",
  metadata: {
    mcp_tool_call_id: "evt_01",
    mcp_tool: TOOL,
    mcp_server_id: "support-tools",
    denied_by: "run_guard",
    request_kind: "mcp_tool_call",
  },
};

const LIMITED = {
  id: "limited-row",
  request_id: "req-429",
  model: "claude",
  provider: "anthropic",
  status_code: 429,
  is_error: true,
  latency_ms: 5,
  cost: "0",
  input_tokens: 1,
  output_tokens: 1,
  total_tokens: 2,
  started_at: "2026-11-20T10:02:00Z",
  metadata: null,
};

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
    data: { results: [DENIED, LIMITED], count: 2 },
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

const cell = (row, label) =>
  row.querySelectorAll("td")[headerLabels().indexOf(label)];

describe("a denied tool call in the Logs grid", () => {
  beforeEach(() => setNarrow(false));

  it("shows a Denied chip in the status cell", () => {
    render(<RequestTable {...props()} />);
    const [denied] = gridRows();
    expect(cell(denied, "Status")).toHaveTextContent(/^Denied by Run guard$/);
    expect(cell(denied, "Status")).not.toHaveTextContent(/^0$/);
  });

  it("shows the MCP tool in the model cell", () => {
    render(<RequestTable {...props()} />);
    const [denied] = gridRows();
    expect(cell(denied, "Model")).toHaveTextContent(TOOL);
  });

  it("never shows the denial message in the row", () => {
    render(<RequestTable {...props()} />);
    const [denied] = gridRows();
    expect(denied).not.toHaveTextContent(FAKE_SECRET);
  });

  it("keeps a 429 without a category as before", () => {
    render(<RequestTable {...props()} />);
    const [, limited] = gridRows();
    expect(cell(limited, "Status")).toHaveTextContent(/^429$/);
    expect(cell(limited, "Model")).toHaveTextContent(/^claude$/);
    expect(limited).not.toHaveTextContent("Denied");
  });
});

describe("a denied tool call in the Logs cards below 640px", () => {
  beforeEach(() => setNarrow(true));

  it("shows a Denied chip and the MCP tool on its card", () => {
    render(<RequestTable {...props()} />);
    const list = screen.getByRole("list", { name: /requests/i });
    const [denied] = within(list).getAllByRole("listitem");
    expect(within(denied).getByText("Denied by Run guard")).toBeInTheDocument();
    expect(within(denied).getByText(TOOL)).toBeInTheDocument();
    expect(denied).not.toHaveTextContent(FAKE_SECRET);
  });

  it("keeps a 429 card without a category as before", () => {
    render(<RequestTable {...props()} />);
    const [, limited] = screen.getAllByRole("listitem");
    expect(within(limited).getByText("429")).toBeInTheDocument();
    expect(within(limited).getByText("claude")).toBeInTheDocument();
    expect(within(limited).queryByText("Denied")).toBeNull();
  });
});
