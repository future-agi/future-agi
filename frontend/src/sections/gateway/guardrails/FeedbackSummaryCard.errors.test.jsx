import React, { forwardRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";

import { MockAgGrid, renderPage } from "./__tests__/helpers";
import FeedbackSummaryCard from "./FeedbackSummaryCard";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get } };
});
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function Grid(props, _ref) {
    return <MockAgGrid {...props} />;
  }),
}));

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

const ROW = {
  check_name: "pii-detection",
  total_feedback: 4,
  correct_count: 3,
  false_positive_count: 1,
  false_negative_count: 0,
  unsure_count: 0,
};

// A summary that is not a bare list (an empty object, or a paged
// `{ results }` body) must still read as "no feedback" or as its rows, never
// as an empty grid with AG Grid's own "No Rows To Show".
describe("Guardrails feedback: empty and narrow layouts", () => {
  beforeEach(() => {
    get.mockReset();
  });
  afterEach(() => {
    window.matchMedia = original;
  });

  it.each([
    ["an empty object", {}],
    ["a paged body with no results", { results: [], count: 0 }],
    ["nothing", null],
  ])(
    "shows the empty tile, not a grid, for %s (wide)",
    async (_name, result) => {
      get.mockResolvedValue({ data: { result } });
      renderPage(<FeedbackSummaryCard />);
      expect(
        await screen.findByText("No feedback recorded"),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Open logs" }),
      ).toBeInTheDocument();
      expect(screen.queryByTestId("ag-grid")).toBeNull();
      expect(screen.queryByTestId("grid-loading")).toBeNull();
      expect(screen.queryByText(/No Rows To Show/i)).toBeNull();
    },
  );

  it("shows the empty tile, not a grid, for an empty object (narrow)", async () => {
    setNarrow(true);
    get.mockResolvedValue({ data: { result: {} } });
    renderPage(<FeedbackSummaryCard />);
    expect(await screen.findByText("No feedback recorded")).toBeInTheDocument();
    expect(screen.queryByTestId("ag-grid")).toBeNull();
    expect(screen.queryByTestId("grid-loading")).toBeNull();
  });

  it("reads the rows of a paged body", async () => {
    get.mockResolvedValue({ data: { result: { results: [ROW], count: 1 } } });
    renderPage(<FeedbackSummaryCard />);
    const row = await screen.findByTestId("row-pii-detection");
    expect(within(row).getByText("75%")).toBeInTheDocument();
  });

  it("lists checks as stacked cards below 640px, with no grid", async () => {
    setNarrow(true);
    get.mockResolvedValue({ data: { result: [ROW] } });
    renderPage(<FeedbackSummaryCard />);
    const card = await screen.findByTestId("stacked-row-card");
    expect(within(card).getByText("PII detection")).toBeInTheDocument();
    expect(within(card).getByText(/Accuracy 75%/)).toBeInTheDocument();
    expect(screen.queryByTestId("ag-grid")).toBeNull();
    expect(screen.queryByTestId("gateway-grid")).toBeNull();
  });
});
