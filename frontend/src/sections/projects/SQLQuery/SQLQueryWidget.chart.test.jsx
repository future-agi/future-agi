import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import SQLQueryWidget from "./SQLQueryWidget";
import useSQLExecution from "./useSQLExecution";

vi.mock("./useSQLExecution", () => ({ default: vi.fn() }));

const widget = (chart) => ({
  id: "widget",
  name: "q",
  chart_config: chart,
  query_config: {
    source: "sql",
    project_id: "project",
    saved_query_id: "saved",
  },
});

const view = (chart) => (
  <ThemeProvider theme={createTheme()}>
    <SQLQueryWidget
      widget={widget(chart)}
      refreshRequestId={0}
      dashboardId="dashboard"
      globalDateRange={null}
      onQuerySettled={vi.fn()}
    />
  </ThemeProvider>
);

describe("SQL dashboard widget chart", () => {
  it("shows the saved query's new chart when the widget's chart changes", () => {
    useSQLExecution.mockReturnValue({
      job: {
        state: "succeeded",
        finished_at: "2026-11-03T12:00:30Z",
        result: {
          columns: [
            { name: "name", type: "String" },
            { name: "n", type: "UInt64" },
          ],
          rows: [
            ["a", 1],
            ["b", 2],
          ],
          elapsed_ms: 5,
          truncated: false,
        },
      },
      busy: false,
      error: "",
      run: vi.fn(),
      cancel: vi.fn(),
    });
    const { rerender } = render(view({ type: "table" }));
    expect(screen.getByRole("tab", { name: "Table" })).toHaveAttribute(
      "aria-selected",
      "true",
    );

    rerender(view({ type: "bar", x: "name", y: "n" }));

    expect(screen.getByRole("tab", { name: "Chart" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });
});
