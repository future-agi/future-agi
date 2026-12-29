import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import RequestTable from "./RequestTable";
import RequestDetailDrawer from "./RequestDetailDrawer";
import FilterPanel from "./FilterPanel";

vi.mock("ag-grid-react", () => import("./__tests__/fakeAgGrid"));
vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));
vi.mock("./hooks/useMetadataValues", () => ({ default: () => ({ data: {} }) }));
vi.mock("../guardrails/FeedbackWidget", () => ({ default: () => null }));

const list = vi.hoisted(() => ({
  state: {
    data: undefined,
    isLoading: false,
    isFetching: false,
    error: { message: "" },
    refetch: () => {},
  },
}));
vi.mock("./hooks/useRequestLogs", () => ({ default: () => list.state }));
const detail = vi.hoisted(() => ({
  state: { data: undefined, isLoading: false, error: null, refetch: () => {} },
}));
vi.mock("./hooks/useRequestDetail", () => ({ default: () => detail.state }));

const props = {
  filters: {},
  setFilter: vi.fn(),
  setFilters: vi.fn(),
  onSelectLog: vi.fn(),
  onClearFilters: vi.fn(),
};

afterEach(() => vi.clearAllMocks());

// Decisions: "Try again", not Retry. A10: an in-shell tile, what happened,
// one button. The old line, "The gateway API did not answer.", said nothing
// the title did not.
describe("Logs error states", () => {
  it("the list's first-load error has one Try again button and a plain line", async () => {
    const user = userEvent.setup();
    const refetch = vi.fn();
    list.state = { ...list.state, error: { message: "" }, refetch };
    render(<RequestTable {...props} />);
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(
      screen.queryByText("The gateway API did not answer."),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText("Request logs could not be loaded"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("The gateway did not respond. Try again in a moment."),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetch).toHaveBeenCalled();
  });

  it("the stale-data warning offers Try again too", () => {
    list.state = {
      ...list.state,
      data: { results: [], count: 0 },
      error: { message: "boom" },
    };
    render(<RequestTable {...props} />);
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(
      screen.getByRole("button", { name: "Try again" }),
    ).toBeInTheDocument();
  });

  it("the drawer's load error says Try again", async () => {
    const user = userEvent.setup();
    const refetch = vi.fn();
    detail.state = { ...detail.state, error: { message: "" }, refetch };
    render(<RequestDetailDrawer open logId="x" onClose={vi.fn()} />);
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(
      screen.queryByText("The gateway API did not answer."),
    ).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetch).toHaveBeenCalled();
  });
});

describe("Logs filter panel labels are sentence case", () => {
  it("reads Date range, Start date, End date, Custom tags, Status code, Clear all", () => {
    render(
      <FilterPanel open onClose={vi.fn()} filters={{}} onApply={vi.fn()} />,
    );
    for (const text of [
      "Date range",
      "Start date",
      "End date",
      "Custom tags",
      "Status code",
    ]) {
      expect(screen.getAllByText(text).length).toBeGreaterThan(0);
    }
    expect(
      screen.getByRole("button", { name: "Clear all" }),
    ).toBeInTheDocument();
    for (const old of [
      "Date Range",
      "Start Date",
      "End Date",
      "Custom Tags",
      "Status Code",
    ]) {
      expect(screen.queryByText(old)).toBeNull();
    }
  });
});
