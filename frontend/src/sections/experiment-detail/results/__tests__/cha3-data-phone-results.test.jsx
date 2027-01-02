// At phone width the Data grid's run columns sit off screen behind the
// `2 more runs ->` chip, so each row's Input cell names both runs' pass / fail
// (or score, when score-only) itself. Wider screens keep the grid as it was.
import React from "react";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import ResultsGrid from "../ResultsGrid";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const runsById = {
  baseline: { run_id: "baseline", label: "#1", status: "Completed" },
  candidate: { run_id: "candidate", label: "#2", status: "Completed" },
};
const passFail = {
  key: "task_success",
  name: "Task success",
  kind: "eval",
  output_type: "pass_fail",
};
const scoreOnly = {
  key: "quality",
  name: "Quality",
  kind: "eval",
  output_type: "score",
};
const cell = (key, value) => ({
  status: "done",
  output: "reply",
  scores: { [key]: { value } },
});
const row = (id, order, text, key, a, b) => ({
  example_id: id,
  row_order: order,
  inputs: { text },
  results: { baseline: cell(key, a), candidate: cell(key, b) },
});
const INVOICE = "Invoice instructions · task 1/2";
const REFUND = "Refund policy · task 2/2";
const passFailRows = [
  row("r1", 1, INVOICE, "task_success", 0, 1),
  row("r2", 2, REFUND, "task_success", 1, 1),
];
const scoreRows = [
  row("r1", 1, INVOICE, "quality", 0.9, 0.25),
  row("r2", 2, REFUND, "quality", 0.5, 0.75),
];

const client = new QueryClient({
  defaultOptions: { queries: { retry: false } },
});
const noop = () => {};

function matchesWidth(query, width) {
  return [...query.matchAll(/\((min|max)-width:\s*([\d.]+)px\)/g)].every(
    ([, range, value]) => (range === "min" ? width >= +value : width <= +value),
  );
}

function openGrid(width, rows, metric) {
  // jsdom has no layout; give the grid the viewport's size so it draws rows.
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(width);
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(800);
  vi.spyOn(HTMLElement.prototype, "offsetParent", "get").mockImplementation(
    function () {
      return this.parentElement;
    },
  );
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({
    x: 0,
    y: 0,
    top: 0,
    left: 0,
    right: width,
    bottom: 800,
    width,
    height: 800,
    toJSON: () => ({}),
  });
  vi.stubGlobal("matchMedia", (query) => ({
    matches: matchesWidth(query, width),
    addListener: noop,
    removeListener: noop,
    addEventListener: noop,
    removeEventListener: noop,
  }));
  render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <div style={{ height: 800, width }}>
          <ResultsGrid
            runIds={["baseline", "candidate"]}
            rows={rows}
            columnDefs={[
              {
                colId: "input",
                headerName: "Input",
                width: 300,
                cellRenderer: "inputCell",
              },
            ]}
            context={{
              runsById,
              baselineId: "baseline",
              defsByKey: { [metric.key]: metric },
              rowHeight: 104,
            }}
            rowHeight={104}
          />
        </div>
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

afterEach(() => {
  cleanup();
  client.clear();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const lineUnder = async (text) => {
  const input = await screen.findByText(text);
  return input
    .closest("[role='gridcell']")
    .querySelector("[data-testid='phone-result-line']");
};

describe.each([390, 360])("Data grid at %ipx", (width) => {
  it("names each run's pass or fail under the Input cell of every row", async () => {
    openGrid(width, passFailRows, passFail);
    expect(await lineUnder(INVOICE)).toHaveTextContent(
      "Baseline #1 fail · Candidate #2 pass",
    );
    expect(await lineUnder(REFUND)).toHaveTextContent(
      "Baseline #1 pass · Candidate #2 pass",
    );
  });

  it("names each run's score when the eval is score-only", async () => {
    openGrid(width, scoreRows, scoreOnly);
    expect(await lineUnder(INVOICE)).toHaveTextContent(
      "Baseline #1 0.90 · Candidate #2 0.25",
    );
    expect(await lineUnder(REFUND)).toHaveTextContent(
      "Baseline #1 0.50 · Candidate #2 0.75",
    );
  });
});

it("shows no result line at a desktop width", async () => {
  openGrid(1440, passFailRows, passFail);
  await screen.findByText(INVOICE);
  await waitFor(() =>
    expect(screen.queryByTestId("phone-result-line")).toBeNull(),
  );
});
