import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import RequestTable from "./RequestTable";

vi.mock("ag-grid-react", () => import("./__tests__/fakeAgGrid"));

const ROWS = [
  {
    id: "log-1",
    model: "gpt-4o-mini",
    provider: "openai",
    path: "/v1/chat/completions",
    status_code: 200,
    latency_ms: 456,
    cost: "0.001000",
    started_at: "2026-05-21T10:01:00Z",
    metadata: null,
  },
  {
    id: "log-2",
    model: "claude",
    provider: "anthropic",
    status_code: 429,
    latency_ms: 5,
    cost: "0.002000",
    started_at: "2026-05-21T10:02:00Z",
    metadata: null,
  },
];
const mockState = {
  data: { results: ROWS, count: 2 },
  isLoading: false,
  error: null,
  refetch: vi.fn(),
};
vi.mock("./hooks/useRequestLogs", () => ({ default: () => mockState }));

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
beforeEach(() => setNarrow(true));
afterEach(() => {
  window.matchMedia = original;
});

describe("RequestTable stacked cards below 640px (G-4)", () => {
  it("renders each log as a card, not the grid", () => {
    render(<RequestTable {...props()} />);
    expect(screen.queryByTestId("ag-grid")).not.toBeInTheDocument();
    const list = screen.getByRole("list", { name: /requests/i });
    expect(within(list).getAllByRole("listitem")).toHaveLength(2);
  });

  it("puts the primary field first and shows status, latency and spend", () => {
    render(<RequestTable {...props()} />);
    const card = within(screen.getAllByRole("listitem")[0]);
    expect(card.getByText("/v1/chat/completions")).toBeInTheDocument();
    expect(card.getByText("200")).toBeInTheDocument();
    expect(card.getByText(/456 ms/)).toBeInTheDocument();
    expect(card.getByText(/\$0\.001/)).toBeInTheDocument();
    expect(card.getByText("10:01", { exact: false })).toBeInTheDocument();
  });

  it("falls back to the model when a log has no path", () => {
    render(<RequestTable {...props()} />);
    expect(
      within(screen.getAllByRole("listitem")[1]).getByText("claude"),
    ).toBeInTheDocument();
  });

  it("opens the same detail as a row click", async () => {
    const p = props();
    render(<RequestTable {...p} />);
    await userEvent.click(
      within(screen.getAllByRole("listitem")[1]).getByText("claude"),
    );
    expect(p.onSelectLog).toHaveBeenCalledWith("log-2");
  });

  it("keeps a sort control working", async () => {
    const p = props();
    render(<RequestTable {...p} />);
    await userEvent.click(screen.getByRole("combobox", { name: /sort by/i }));
    await userEvent.click(screen.getByRole("option", { name: /slowest/i }));
    expect(p.setFilters).toHaveBeenCalledWith(
      expect.objectContaining({ sort: "-latency_ms", page: "1" }),
    );
  });

  it("keeps pagination", () => {
    render(<RequestTable {...props()} />);
    expect(screen.getByText(/rows per page/i)).toBeInTheDocument();
  });

  it("keeps the grid at 640px and wider", () => {
    setNarrow(false);
    render(<RequestTable {...props()} />);
    expect(screen.getByTestId("ag-grid")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: /requests/i })).toBeNull();
  });
});
