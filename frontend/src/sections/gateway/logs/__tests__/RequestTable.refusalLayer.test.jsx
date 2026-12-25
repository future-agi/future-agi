import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import RequestTable from "../RequestTable";
import { statusOf } from "../logStatus";

// A refused tool call names the layer that refused it, on the 390 px card
// without a tap and in the desktop Status column, in the same words (one
// helper, logStatus.js statusOf().refusal).

vi.mock("ag-grid-react", () => import("./fakeAgGrid"));

const denied = (id, errorCode, deniedBy) => ({
  id,
  request_id: `req-${id}`,
  model: "",
  provider: "mcp",
  status_code: 0,
  is_error: true,
  error_code: errorCode,
  error_source: "gateway",
  error_category: "denied",
  latency_ms: 3,
  cost: "0",
  input_tokens: 0,
  output_tokens: 0,
  total_tokens: 0,
  started_at: "2026-11-20T10:00:00Z",
  metadata: {
    mcp_tool: `support-tools__${id}`,
    ...(deniedBy && { denied_by: deniedBy }),
  },
});

const CASES = [
  [
    "run guard",
    denied("runguard", "agent_run_paused", "run_guard"),
    "Denied by Run guard",
  ],
  [
    "budget",
    denied("budget", "tool_budget_exhausted", "budget"),
    "Denied by Budget",
  ],
  [
    "access rule",
    denied("rule", "tool_denied", "policy"),
    "Denied by Gateway policy",
  ],
  [
    "registry rule",
    denied("registry", "unknown_tool", "registry"),
    "Denied by MCP registry",
  ],
  [
    "guardrail",
    denied("guard", "tool_call_blocked", undefined),
    "Denied by Guardrail",
  ],
  [
    "guardrail on the result",
    denied("guard-result", "tool_result_blocked", "policy"),
    "Denied by Guardrail",
  ],
  ["unknown layer", denied("plain", undefined, undefined), "Denied"],
];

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
const originalWidth = window.innerWidth;
function setNarrow(narrow) {
  window.innerWidth = narrow ? 390 : 1440;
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
    data: { results: CASES.map(([, row]) => row), count: CASES.length },
    isLoading: false,
    error: null,
  });
});
afterEach(() => {
  window.matchMedia = original;
  window.innerWidth = originalWidth;
});

describe("a refused call's card at 390px", () => {
  beforeEach(() => setNarrow(true));

  it.each(CASES.map((c, i) => [c[0], i, c[2]]))(
    "names the layer for %s on the card",
    (_name, index, wording) => {
      render(<RequestTable {...props()} />);
      const list = screen.getByRole("list", { name: /requests/i });
      const card = within(list).getAllByRole("listitem")[index];
      expect(within(card).getByText(wording)).toBeVisible();
      expect(statusOf(CASES[index][1]).refusal).toBe(wording);
    },
  );
});

describe("the same row in the desktop Status column", () => {
  beforeEach(() => setNarrow(false));

  it.each(CASES.map((c, i) => [c[0], i, c[2]]))(
    "reads the card's wording for %s",
    (_name, index, wording) => {
      render(<RequestTable {...props()} />);
      const grid = within(screen.getByTestId("ag-grid"));
      const labels = grid
        .getAllByRole("columnheader")
        .map((th) => th.textContent);
      const row = grid.getAllByRole("row").slice(1)[index];
      const cell = row.querySelectorAll("td")[labels.indexOf("Status")];
      expect(cell).toHaveTextContent(new RegExp(`^${wording}$`));
    },
  );
});
