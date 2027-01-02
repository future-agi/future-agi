// (layout: Input text and result line stack) At phone width the Data grid's run columns sit off screen behind the
// `2 more runs ->` chip, so each row's Input cell names both runs' pass / fail
// (or score, when score-only) itself. Wider screens keep the grid as it was.
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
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

const client = new QueryClient({
  defaultOptions: { queries: { retry: false } },
});
const noop = () => {};

function matchesWidth(query, width) {
  return [...query.matchAll(/\((min|max)-width:\s*([\d.]+)px\)/g)].every(
    ([, range, value]) => (range === "min" ? width >= +value : width <= +value),
  );
}

function openGrid(width, rows, metric, { density, rowHeight = 104 } = {}) {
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
              rowHeight,
              ...(density ? { density } : {}),
            }}
            rowHeight={rowHeight}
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


const ROW = 104;
const LINE_H = 20; // one clamped Input line
const PAD = 16; // cell padding the Input text sits inside
const RESULT_LINE_MAX = 36; // two 16px result lines + 4px bottom padding

const cellOf = async (text) =>
  (await screen.findByText(text)).closest("[role='gridcell']");
const rowOf = (cell) => cell.closest("[role='row']");

// jsdom has no layout, so the check is on the layout contract: the Input box
// clips (overflow hidden) above a sibling result line in normal flow, and the
// Input text's line clamp fits whole lines inside the row minus that line.
function expectStacked(cell) {
  const line = cell.querySelector("[data-testid='phone-result-line']");
  const box = line.previousElementSibling;
  expect(line).not.toBeNull();
  expect(box).not.toBeNull();
  expect(box.parentElement).toBe(line.parentElement);
  expect(box.compareDocumentPosition(line)).toBe(
    Node.DOCUMENT_POSITION_FOLLOWING,
  );
  expect(box.contains(line)).toBe(false);
  expect(getComputedStyle(box).overflow).toBe("hidden");
  const lineStyle = getComputedStyle(line);
  expect(["absolute", "fixed"]).not.toContain(lineStyle.position);
  const clamped = [...box.querySelectorAll("*")].find(
    (el) => getComputedStyle(el).webkitLineClamp,
  );
  expect(clamped).toBeTruthy();
  const lines = Number(getComputedStyle(clamped).webkitLineClamp);
  expect(lines).toBeGreaterThanOrEqual(1);
  expect(lines * LINE_H + PAD).toBeLessThanOrEqual(ROW - RESULT_LINE_MAX);
}

describe.each([390, 360])("Data grid Input cell at %ipx", (width) => {
  it("keeps the Input text and the result line stacked without overlap", async () => {
    openGrid(width, passFailRows, passFail);
    const cell = await cellOf(INVOICE);
    expect(cell).toHaveTextContent(INVOICE);
    expect(
      cell.querySelector("[data-testid='phone-result-line']"),
    ).toHaveTextContent("Baseline #1 fail · Candidate #2 pass");
    expectStacked(cell);
    expectStacked(await cellOf(REFUND));
  });

  it("keeps the row height the grid was given", async () => {
    openGrid(width, passFailRows, passFail);
    const row = rowOf(await cellOf(INVOICE));
    expect(row.style.height).toBe(`${ROW}px`);
  });
});

it("leaves the desktop cell and row height as they were", async () => {
  openGrid(1440, passFailRows, passFail);
  const cell = await cellOf(INVOICE);
  expect(cell.querySelector("[data-testid='phone-result-line']")).toBeNull();
  const clamped = [...cell.querySelectorAll("*")].find(
    (el) => getComputedStyle(el).webkitLineClamp,
  );
  // The full-row clamp: floor((104 - 16) / 20) lines.
  expect(getComputedStyle(clamped).webkitLineClamp).toBe("4");
  expect(rowOf(cell).style.height).toBe(`${ROW}px`);
});

// Phones under 1080 px high open the results in compact density (44 px rows),
// where the Input is one line with 6 px above and below it.
const COMPACT_ROW = 44;
const COMPACT_INPUT = LINE_H + 12;

describe.each([390, 360])("Compact Data grid Input cell at %ipx", (width) => {
  it("grows the row so the one-line Input and the result line both fit", async () => {
    openGrid(width, passFailRows, passFail, {
      density: "compact",
      rowHeight: COMPACT_ROW,
    });
    const cell = await cellOf(INVOICE);
    const line = cell.querySelector("[data-testid='phone-result-line']");
    expect(line).toHaveTextContent("Baseline #1 fail · Candidate #2 pass");
    const height = parseFloat(rowOf(cell).style.height);
    expect(height - RESULT_LINE_MAX).toBeGreaterThanOrEqual(COMPACT_INPUT);
  });

  it("clamps the result line to the two lines kept for it", async () => {
    openGrid(width, passFailRows, passFail, {
      density: "compact",
      rowHeight: COMPACT_ROW,
    });
    const cell = await cellOf(INVOICE);
    const line = cell.querySelector("[data-testid='phone-result-line']");
    expect(getComputedStyle(line).webkitLineClamp).toBe("2");
    expect(getComputedStyle(line).overflow).toBe("hidden");
  });
});

it("leaves the desktop compact row height as it was", async () => {
  openGrid(1440, passFailRows, passFail, {
    density: "compact",
    rowHeight: COMPACT_ROW,
  });
  const cell = await cellOf(INVOICE);
  expect(cell.querySelector("[data-testid='phone-result-line']")).toBeNull();
  expect(rowOf(cell).style.height).toBe(`${COMPACT_ROW}px`);
});
