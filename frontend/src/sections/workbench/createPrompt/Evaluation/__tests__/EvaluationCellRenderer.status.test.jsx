/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import EvaluationCellRenderer from "../../EvaluationCellRenderer";
import { OriginTypes } from "src/sections/common/DevelopCellRenderer/CellRenderers/cellRendererHelper";

vi.mock("src/utils/safe-markdown", () => ({
  default: ({ children }) => <span>{children}</span>,
}));
vi.mock("src/components/CellActionButton/CellRunButton", () => ({
  default: ({ show, onClick, children }) => (
    <div>
      {children}
      {show && (
        <button type="button" onClick={onClick}>
          Run evaluation
        </button>
      )}
    </div>
  ),
}));
vi.mock(
  "src/sections/common/DevelopCellRenderer/CellRenderers/RunningSkeletonRenderer",
  () => ({
    default: () => <div data-testid="running-skeleton">Loading...</div>,
  }),
);
vi.mock(
  "src/sections/common/DevelopCellRenderer/CellRenderers/EvaluateCellRendererWrapper",
  () => ({
    default: ({ value }) => <div data-testid="eval-value">{value}</div>,
  }),
);
vi.mock(
  "src/sections/common/DevelopCellRenderer/CellRenderers/ErrorCellRenderer",
  () => ({
    default: () => <div data-testid="eval-error">Error</div>,
  }),
);
vi.mock(
  "../../Playground/OutputSection/PromptLoading/PromptLoading",
  () => ({
    default: () => <div data-testid="prompt-loading" />,
  }),
);
vi.mock("../../Playground/OutputSection/ThinkingBlock", () => ({
  default: () => null,
}));
vi.mock("../context/WorkbenchEvaluationContext", () => ({
  useWorkbenchEvaluationContext: () => ({ isEvaluationDrawerOpen: false }),
}));

function buildParams(value, handleClick = vi.fn()) {
  return {
    value,
    node: { rowIndex: 0 },
    colDef: { headerComponentParams: { col: {} } },
    column: {
      colDef: {
        originType: OriginTypes.EVALUATION,
        cellRendererParams: {
          col: {
            handleClick,
            evalTemplateId: "eval1",
          },
        },
        headerComponentParams: {
          col: {
            template_version: "v1",
          },
        },
      },
    },
  };
}

describe("EvaluationCellRenderer status handling", () => {
  it("renders NA with a clickable run button (not a loading skeleton) for idle NotStarted cells", () => {
    const handleClick = vi.fn();
    render(
      <EvaluationCellRenderer
        {...buildParams(
          { status: "NotStarted", value: null, output: null },
          handleClick,
        )}
      />,
    );

    expect(screen.queryByTestId("running-skeleton")).not.toBeInTheDocument();
    expect(screen.getByText("NA")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Run evaluation" }));
    expect(handleClick).toHaveBeenCalledWith(
      OriginTypes.EVALUATION,
      0,
      "v1",
      "eval1",
    );
  });

  it("renders RunningSkeletonRenderer when status is Running", () => {
    render(
      <EvaluationCellRenderer
        {...buildParams({ status: "Running", value: null, output: null })}
      />,
    );

    expect(screen.getByTestId("running-skeleton")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Run evaluation" }),
    ).not.toBeInTheDocument();
  });
});
