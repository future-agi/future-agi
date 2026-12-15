import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import RequestTable from "../RequestTable";

// A denied MCP tool call on the desktop Logs grid: a click on its Denied
// chip opens the row like a click anywhere else on it (the chip does not
// let the click fall through to the cell under it), and the row says which
// layer refused the call, as the phone drawer does.

vi.mock("ag-grid-react", () => import("./fakeAgGrid"));

const DENIED = {
  id: "denied-row",
  request_id: "mcp_evt_01",
  model: "",
  provider: "mcp",
  status_code: 0,
  is_error: true,
  error_code: "policy_unavailable",
  error_source: "gateway",
  error_category: "denied",
  latency_ms: 0,
  cost: "0",
  input_tokens: 0,
  output_tokens: 0,
  total_tokens: 0,
  started_at: "2026-11-20T10:01:00Z",
  metadata: {
    mcp_tool_call_id: "evt_01",
    mcp_tool: "mock__echo",
    mcp_server_id: "mock",
    denied_by: "run_guard",
    request_kind: "mcp_tool_call",
  },
};

const mockState = vi.hoisted(() => ({
  data: undefined,
  isLoading: false,
  error: null,
  refetch: () => {},
}));
vi.mock("../hooks/useRequestLogs", () => ({ default: () => mockState }));

beforeEach(() => {
  Object.assign(mockState, {
    data: { results: [DENIED], count: 1 },
    isLoading: false,
    error: null,
  });
});

const props = () => ({
  filters: {},
  setFilter: vi.fn(),
  setFilters: vi.fn(),
  onSelectLog: vi.fn(),
  onClearFilters: vi.fn(),
});

const deniedRow = () =>
  within(screen.getByTestId("ag-grid")).getAllByRole("row").slice(1)[0];

describe("a denied tool call row on the desktop Logs grid", () => {
  it("opens the request when its Denied chip is clicked", async () => {
    const user = userEvent.setup();
    const p = props();
    render(<RequestTable {...p} />);
    await user.click(within(deniedRow()).getByText(/^Denied/));
    expect(p.onSelectLog).toHaveBeenCalledWith("denied-row");
  });

  it("names the layer that refused the call in the row", () => {
    render(<RequestTable {...props()} />);
    expect(deniedRow()).toHaveTextContent("Refused by Run guard");
  });
});
