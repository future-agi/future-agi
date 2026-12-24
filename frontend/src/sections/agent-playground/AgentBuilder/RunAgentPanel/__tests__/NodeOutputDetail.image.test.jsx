/* eslint-disable react/prop-types */
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { useGetNodeExecutionDetail } from "src/api/agent-playground/agent-playground";
import NodeOutputDetail from "../NodeOutputDetail";

vi.mock("src/api/agent-playground/agent-playground", () => ({
  useGetNodeExecutionDetail: vi.fn(),
}));

// Draws each cell with the column's own renderer.
vi.mock("src/components/ag-grid/AgGridReact", () => ({
  AgGridReact: ({ rowData, columnDefs }) =>
    (rowData ?? []).map((row) =>
      columnDefs.map(({ field, cellRenderer: Cell }) => (
        <Cell key={field} value={row[field]} />
      )),
    ),
}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));

const renderOutput = (payload) => {
  useGetNodeExecutionDetail.mockReturnValue({
    data: {
      node_execution_id: "node-1",
      status: "success",
      inputs: [{ payload: "draw a cat" }],
      outputs: [{ payload }],
    },
    isLoading: false,
    isError: false,
  });
  render(<NodeOutputDetail executionId="exec-1" nodeExecutionId="node-1" />);
};

describe("NodeOutputDetail - image links", () => {
  it("shows the picture together with its link", () => {
    renderOutput("https://a.example/cat.png");
    expect(screen.getByAltText("node output")).toHaveAttribute(
      "src",
      "https://a.example/cat.png",
    );
    expect(screen.getByText("https://a.example/cat.png")).toBeInTheDocument();
  });

  it.each([
    "https://a.example/1.png, https://a.example/2.png",
    "https://a.example/report is ready, logo: https://a.example/logo.png",
  ])("keeps an answer with more than one link as text: %s", (answer) => {
    renderOutput(answer);
    expect(screen.getByText(answer)).toBeInTheDocument();
    expect(screen.queryByAltText("node output")).not.toBeInTheDocument();
  });
});
