import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import CustomDevelopDetailColumn from "../CustomDevelopDetailColumn";

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

vi.mock("src/components/svg-color", () => ({
  default: (props) => <span data-testid="svg-color" {...props} />,
}));

const baseProps = {
  displayName: "My Column",
  showColumnMenu: () => {},
  eGridHeader: { style: {} },
  api: null,
};

const colWithOrigin = (overrides = {}) => ({
  id: "col-1",
  originType: "evaluation",
  dataType: "text",
  ...overrides,
});

describe("CustomDevelopDetailColumn status indicator", () => {
  it("renders a running spinner when the column status is Running", () => {
    render(
      <CustomDevelopDetailColumn
        {...baseProps}
        col={colWithOrigin({ status: "Running" })}
      />,
    );
    expect(screen.getByTestId("column-status-running")).toBeInTheDocument();
    expect(
      screen.queryByTestId("column-status-queued"),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("column-status-error")).not.toBeInTheDocument();
  });

  it("renders a running spinner for other computing statuses", () => {
    const { rerender } = render(
      <CustomDevelopDetailColumn
        {...baseProps}
        col={colWithOrigin({ status: "Editing" })}
      />,
    );
    expect(screen.getByTestId("column-status-running")).toBeInTheDocument();

    rerender(
      <CustomDevelopDetailColumn
        {...baseProps}
        col={colWithOrigin({ status: "PartialRun" })}
      />,
    );
    expect(screen.getByTestId("column-status-running")).toBeInTheDocument();

    rerender(
      <CustomDevelopDetailColumn
        {...baseProps}
        col={colWithOrigin({ status: "ExperimentEvaluation" })}
      />,
    );
    expect(screen.getByTestId("column-status-running")).toBeInTheDocument();
  });

  it("renders a queued clock icon when the column status is NotStarted", () => {
    render(
      <CustomDevelopDetailColumn
        {...baseProps}
        col={colWithOrigin({ status: "NotStarted" })}
      />,
    );
    expect(screen.getByTestId("column-status-queued")).toBeInTheDocument();
    expect(
      screen.queryByTestId("column-status-running"),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("column-status-error")).not.toBeInTheDocument();
  });

  it.each(["Failed", "failed", "Error"])(
    "renders an error icon when the column status is %s",
    (status) => {
      render(
        <CustomDevelopDetailColumn
          {...baseProps}
          col={colWithOrigin({ status })}
        />,
      );
      expect(screen.getByTestId("column-status-error")).toBeInTheDocument();
      expect(
        screen.queryByTestId("column-status-running"),
      ).not.toBeInTheDocument();
    },
  );

  it("renders an error icon when the column status is error", () => {
    render(
      <CustomDevelopDetailColumn
        {...baseProps}
        col={colWithOrigin({ status: "error" })}
      />,
    );
    expect(screen.getByTestId("column-status-error")).toBeInTheDocument();
    expect(
      screen.queryByTestId("column-status-running"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("column-status-queued"),
    ).not.toBeInTheDocument();
  });

  it("renders no status indicator when the column is completed", () => {
    render(
      <CustomDevelopDetailColumn
        {...baseProps}
        col={colWithOrigin({ status: "completed" })}
      />,
    );
    expect(
      screen.queryByTestId("column-status-running"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("column-status-queued"),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("column-status-error")).not.toBeInTheDocument();
  });

  it("renders no status indicator when the status is absent", () => {
    render(
      <CustomDevelopDetailColumn
        {...baseProps}
        col={colWithOrigin({ status: undefined })}
      />,
    );
    expect(
      screen.queryByTestId("column-status-running"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("column-status-queued"),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("column-status-error")).not.toBeInTheDocument();
  });

  it("still renders the column display name regardless of status", () => {
    render(
      <CustomDevelopDetailColumn
        {...baseProps}
        col={colWithOrigin({ status: "Running" })}
      />,
    );
    expect(screen.getByText("My Column")).toBeInTheDocument();
  });

  it("shows a Run Prompt column's averages in the dataset grid header", () => {
    render(
      <CustomDevelopDetailColumn
        {...baseProps}
        versioned
        datasetId="ds-1"
        col={colWithOrigin({
          originType: "run_prompt",
          status: "Completed",
          metadata: {
            run_prompt: false,
            run_prompt_id: [],
            average_latency: 2000,
            average_tokens: 30,
            average_cost: 0.0012,
          },
        })}
      />,
    );
    ["avg 2.0 s", "30 tok", "$0.0012"].forEach((text) =>
      expect(screen.getByText(text)).toBeInTheDocument(),
    );
  });

  it("shows origin-aware error tooltip copy for OTHERS vs runnable columns", () => {
    const { rerender } = render(
      <CustomDevelopDetailColumn
        {...baseProps}
        col={colWithOrigin({ originType: "OTHERS", status: "Failed" })}
      />,
    );
    expect(screen.getByTestId("column-status-error")).toHaveAttribute(
      "aria-label",
      "This column failed to process. Edit cells or re-import to fix.",
    );

    rerender(
      <CustomDevelopDetailColumn
        {...baseProps}
        col={colWithOrigin({ originType: "python_code", status: "Failed" })}
      />,
    );
    expect(screen.getByTestId("column-status-error")).toHaveAttribute(
      "aria-label",
      "This column failed to run. Open the column menu to retry.",
    );
  });

  it("shows descriptive tooltips on Running and Uploading spinners", () => {
    const { rerender } = render(
      <CustomDevelopDetailColumn
        {...baseProps}
        col={colWithOrigin({ originType: "OTHERS", status: "Running" })}
      />,
    );
    expect(screen.getByTestId("column-status-running")).toHaveAttribute(
      "aria-label",
      "Processing this column…",
    );

    rerender(
      <CustomDevelopDetailColumn
        {...baseProps}
        col={colWithOrigin({ originType: "OTHERS", status: "Uploading" })}
      />,
    );
    expect(screen.getByTestId("column-status-running")).toHaveAttribute(
      "aria-label",
      "Uploading media for this column…",
    );
  });
});
