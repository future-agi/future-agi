import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";
import { copyToClipboard } from "src/utils/copyToClipboard";
import QueryResults from "./QueryResults";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/copyToClipboard", () => ({ copyToClipboard: vi.fn() }));

const TRACE = "4bf92f3577b34da6a3ce929d0e0e4736";
const TREE = "agent.run        812ms  OK\n├─ llm.chat      640ms  OK";
// SHOW TREE as the server answers it: one summary row, the tree and its JSON.
const treeResult = {
  dialect: "atql",
  columns: [
    { name: "trace_id", type: "String" },
    { name: "spans", type: "Int64" },
  ],
  rows: [[TRACE, 2]],
  row_count: 1,
  elapsed_ms: 4,
  text: TREE,
  detail: { trace_id: TRACE, span_count: 2 },
};
const rowsResult = {
  columns: [
    { name: "trace_id", type: "String" },
    { name: "spans", type: "Int64" },
  ],
  rows: [
    [TRACE, 2],
    ["'; DROP TABLE spans; --", 1],
    [null, 0],
  ],
  elapsed_ms: 4,
};
const element = (props) => (
  <ThemeProvider theme={createTheme()}>
    <QueryResults {...props} />
  </ThemeProvider>
);
const tabs = () => screen.getAllByRole("tab").map((tab) => tab.textContent);
const pick = (name) =>
  fireEvent.click(screen.getByRole("tab", { name, exact: true }));

beforeEach(() => vi.clearAllMocks());

describe("ATQL text results", () => {
  it("opens on the exact text, with its summary row and JSON one tab away", () => {
    render(element({ result: treeResult }));
    expect(tabs()).toEqual(["Tree / Text", "Table", "JSON"]);
    expect(
      screen.getByRole("tab", { name: "Tree / Text", exact: true }),
    ).toHaveAttribute("aria-selected", "true");
    const region = screen.getByRole("region", { name: "ATQL text result" });
    expect(region.textContent).toBe(TREE);
    expect(getComputedStyle(region).whiteSpace).toBe("pre");
    expect(getComputedStyle(region).fontFamily).toBe("monospace");
    expect(screen.getByText("1 rows · 2 columns · 4 ms")).toBeVisible();
    pick("Table");
    expect(screen.getByRole("table")).toHaveTextContent(TRACE);
    pick("JSON");
    expect(
      screen.getByRole("region", { name: "ATQL structured result" }),
    ).toHaveTextContent("span_count");
  });

  it("shows text that comes without rows or detail", () => {
    render(element({ result: { text: TREE, elapsed_ms: 2 } }));
    expect(tabs()).toEqual(["Tree / Text"]);
    expect(screen.getByRole("region").textContent).toBe(TREE);
    expect(screen.getByText("2 ms")).toBeVisible();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("renders markup in the text as text", () => {
    render(element({ result: { text: "<img src=x onerror=alert(1)>" } }));
    expect(screen.getByText("<img src=x onerror=alert(1)>")).toBeVisible();
    expect(document.querySelector("img")).toBeNull();
  });

  it("switches to the text when it arrives after the panel mounts", () => {
    const { rerender } = render(element({ showEditorGuidance: false }));
    expect(screen.getByText("Waiting for query results")).toBeVisible();
    rerender(element({ result: treeResult, showEditorGuidance: false }));
    expect(screen.getByRole("region").textContent).toBe(TREE);
  });

  it("never records a view other than table for a text result", () => {
    const onChartChange = vi.fn();
    render(
      element({
        result: treeResult,
        chart: { type: "bar", x: "trace_id", y: "spans" },
        onChartChange,
      }),
    );
    pick("Table");
    pick("JSON");
    expect(onChartChange).toHaveBeenCalled();
    for (const [chart] of onChartChange.mock.calls)
      expect(chart).toEqual({ type: "table" });
  });

  it.each([
    [true, "Result copied"],
    [false, "Clipboard unavailable. Select the text to copy."],
  ])("copies the text and reports the outcome (%s)", async (ok, message) => {
    copyToClipboard.mockResolvedValue(ok);
    render(element({ result: treeResult }));
    fireEvent.click(screen.getByRole("button", { name: "Copy text" }));
    expect(copyToClipboard).toHaveBeenCalledWith(TREE);
    await waitFor(() =>
      expect(enqueueSnackbar.mock.calls.at(-1)[0]).toBe(message),
    );
  });

  it("opens a command that answers in rows, such as CLUSTER, on its table", () => {
    render(element({ result: { ...rowsResult, detail: [{ cluster_id: 0 }] } }));
    expect(tabs()).toEqual(["Table", "Chart", "JSON"]);
    expect(screen.getByRole("table")).toBeVisible();
  });

  it("leaves rows-only results with their table and chart tabs", () => {
    render(element({ result: { ...rowsResult, text: null, detail: null } }));
    expect(tabs()).toEqual(["Table", "Chart"]);
    expect(screen.getByRole("table")).toBeVisible();
  });
});

describe("Inspect Tree action", () => {
  it("is offered on well-formed trace IDs only", () => {
    const onInspectTree = vi.fn();
    render(element({ result: rowsResult, onInspectTree }));
    const buttons = screen.getAllByRole("button", {
      name: /^Inspect Tree in ATQL/,
    });
    expect(buttons).toHaveLength(1);
    expect(buttons[0]).toHaveAccessibleName(`Inspect Tree in ATQL: ${TRACE}`);
    fireEvent.click(buttons[0]);
    expect(onInspectTree).toHaveBeenCalledWith(TRACE);
  });

  it("is absent where there is no editor to open, as on a dashboard", () => {
    render(element({ result: rowsResult, showEditorGuidance: false }));
    expect(
      screen.queryByRole("button", { name: /Inspect Tree/ }),
    ).not.toBeInTheDocument();
  });
});
