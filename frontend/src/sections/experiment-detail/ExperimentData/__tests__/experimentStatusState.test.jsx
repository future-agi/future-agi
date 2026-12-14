import { describe, it, expect } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import CustomCellRender from "src/sections/common/DevelopCellRenderer/CustomCellRender";
import {
  hasErroredExperimentOutput,
  isFailedExperimentStatus,
  isTerminalExperimentStatus,
} from "../Common";
import { ORIGIN_OF_COLUMNS } from "src/utils/constants";

const buildEvalCellProps = ({
  cellStatus = "running",
  experimentStatus = null,
  outputStatus = "success",
} = {}) => {
  const col = {
    id: "eval_col_1",
    originType: "evaluation",
    dataType: "text",
    status: "Running",
  };
  const colDef = {
    originType: "evaluation",
    dataType: "text",
    col,
  };
  return {
    originOfColumn: ORIGIN_OF_COLUMNS.EXPERIMENT,
    column: { colId: "eval_col_1", colDef },
    colDef,
    data: {
      row_id: "row-1",
      rowId: "row-1",
      output_col_1: {
        status: outputStatus,
        value: outputStatus === "error" ? "Model error" : "ok",
      },
      eval_col_1: cellStatus ? { status: cellStatus, value: null } : undefined,
    },
    context: {
      experimentStatus,
      outputColumnIds: ["output_col_1"],
    },
  };
};

describe("Experiment terminal status helpers", () => {
  it("treats Completed, Failed, Error, and Cancelled as terminal statuses", () => {
    expect(isTerminalExperimentStatus("Completed")).toBe(true);
    expect(isTerminalExperimentStatus("PartialCompleted")).toBe(true);
    expect(isTerminalExperimentStatus("Failed")).toBe(true);
    expect(isTerminalExperimentStatus("FAILED")).toBe(true);
    expect(isTerminalExperimentStatus("Error")).toBe(true);
    expect(isTerminalExperimentStatus("Cancelled")).toBe(true);
    expect(isTerminalExperimentStatus("In Progress")).toBe(false);
    expect(isTerminalExperimentStatus("Running")).toBe(false);
    expect(isTerminalExperimentStatus(null)).toBe(false);
  });

  it("identifies failed experiment statuses separately from Completed", () => {
    expect(isFailedExperimentStatus("Failed")).toBe(true);
    expect(isFailedExperimentStatus("Error")).toBe(true);
    expect(isFailedExperimentStatus("Completed")).toBe(false);
    expect(isFailedExperimentStatus("Running")).toBe(false);
  });

  it("detects errored prompt/agent output cells on the same row", () => {
    expect(
      hasErroredExperimentOutput(
        { output_col_1: { status: "error" } },
        ["output_col_1"],
      ),
    ).toBe(true);
    expect(
      hasErroredExperimentOutput(
        { output_col_1: { status: "success" } },
        ["output_col_1"],
      ),
    ).toBe(false);
  });
});

const renderWithQueryClient = (ui) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>,
  );
};

describe("CustomCellRender failed experiment evaluation state", () => {
  it("renders error state instead of loading when experiment status is Failed", () => {
    renderWithQueryClient(
      <CustomCellRender
        {...buildEvalCellProps({
          cellStatus: "running",
          experimentStatus: "Failed",
        })}
      />,
    );
    expect(screen.getByText(/Eval failed because output was not generated/i)).toBeInTheDocument();
  });

  it("renders error state instead of loading when the row output cell errored", () => {
    renderWithQueryClient(
      <CustomCellRender
        {...buildEvalCellProps({
          cellStatus: null,
          experimentStatus: "Running",
          outputStatus: "error",
        })}
      />,
    );
    expect(screen.getByText(/Eval failed because output was not generated/i)).toBeInTheDocument();
  });

  it("keeps loading skeleton while experiment is Running and output has not errored", () => {
    const { container } = renderWithQueryClient(
      <CustomCellRender
        {...buildEvalCellProps({
          cellStatus: "running",
          experimentStatus: "Running",
          outputStatus: "success",
        })}
      />,
    );
    expect(
      screen.queryByText(/Eval failed because output was not generated/i),
    ).not.toBeInTheDocument();
    expect(container.querySelector(".MuiSkeleton-root")).toBeInTheDocument();
  });
});
