import React from "react";
import { act } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import CompareDatasetDetailContent, {
  StatusCellRenderer,
} from "../CompareDatasetDetailDrawer/CompareDatasetDetailContent";

const { grids, cards, modal } = vi.hoisted(() => ({
  grids: [],
  cards: [],
  modal: { props: null },
}));

vi.mock("src/components/ag-grid/AgGridReact", () => ({
  AgGridReact: (props) => {
    grids.push(props);
    return null;
  },
}));
vi.mock("src/utils/ag-grid-setup", () => ({}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => undefined }));
vi.mock("src/theme/ag-theme", () => ({
  AG_THEME_OVERRIDES: { noHeaderBorder: {} },
}));
vi.mock("src/sections/common/DatapointCard", () => ({
  default: (props) => {
    cards.push(props);
    return <div data-testid="datapoint">{props.value?.cell_value}</div>;
  },
}));
vi.mock("src/components/custom-audio/AudioDatapointCard", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/ImagesDatapointCard", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/experiment-detail/ExperimentData/ExperimentDescriptionCell",
  () => ({ default: () => null }),
);
vi.mock(
  "src/sections/experiment-detail/ExperimentData/ViewEvalDetailsModal",
  () => ({
    default: (props) => {
      modal.props = props;
      return null;
    },
  }),
);
vi.mock(
  "../CompareDatasetDetailDrawer/CompareDatasetEvalsAddFeedbackForm",
  () => ({ default: () => null }),
);

// column_config and row cells exactly as CompareDatasetsView and
// GetCompareDatasetRow emit them (snake_case, no camelCase aliases).
const columnConfig = [
  {
    id: "base",
    name: "input",
    data_type: "text",
    origin_type: "OTHERS",
    dataset_id: "ds-a",
    source_id: null,
    group: { id: "base", name: "input", origin: "Dataset" },
  },
  {
    id: "out-a",
    name: "Left set",
    data_type: "text",
    origin_type: "OTHERS",
    dataset_id: "ds-a",
    source_id: null,
    group: { id: "g-out", name: "output", origin: "Dataset" },
  },
  {
    id: "out-b",
    name: "Right set",
    data_type: "text",
    origin_type: "OTHERS",
    dataset_id: "ds-b",
    source_id: null,
    group: { id: "g-out", name: "output", origin: "Dataset" },
  },
  {
    id: "ev-b",
    name: "Right set",
    data_type: "text",
    origin_type: "evaluation",
    dataset_id: "ds-b",
    source_id: "metric-src",
    group: { id: "g-ev", name: "tone", origin: "Evaluation" },
  },
];

const diffWords = [
  { text: "left", status: "removed" },
  { text: "right", status: "added" },
];
const row = {
  row_id: "r-1",
  base: { cell_value: "q-1", cell_row_id: "row-a" },
  "out-a": {
    cell_value: "left words",
    cell_diff_value: null,
    cell_row_id: "row-a",
  },
  "out-b": {
    cell_value: "right words",
    cell_diff_value: diffWords,
    cell_row_id: "row-b",
  },
  "ev-b": {
    cell_value: "['Passed']",
    cell_row_id: "row-b",
    value_infos: { reason: "polite" },
  },
};

const renderContent = (props) =>
  render(
    <CompareDatasetDetailContent
      onClose={vi.fn()}
      row={row}
      columnConfig={columnConfig}
      showDiff={false}
      setShowDiff={vi.fn()}
      handleToggleDiff={vi.fn()}
      nextRowId={null}
      prevRowId={null}
      handleFetchNextRow={vi.fn()}
      handleFetchPrevRow={vi.fn()}
      isPending={false}
      {...props}
    />,
  );

describe("CompareDatasetDetailContent reads the compare API's field names", () => {
  beforeEach(() => {
    grids.length = 0;
    cards.length = 0;
    modal.props = null;
  });

  it("shows one column per dataset with each dataset's own values", () => {
    renderContent();

    expect(screen.getByText("Left set")).toBeInTheDocument();
    expect(screen.getByText("Right set")).toBeInTheDocument();
    expect(
      screen.getAllByTestId("datapoint").map((node) => node.textContent),
    ).toEqual(["left words", "right words"]);

    // The latest render, after the diff tracker effect has run.
    const right = cards
      .filter((card) => card.value?.cell_value === "right words")
      .at(-1);
    expect(right.column).toEqual({ dataType: "text", headerName: "output" });
    // The Difference tab reads cellDiffValue from the snake_case cell.
    expect(right.showDiff).toEqual(diffWords);
    expect(right.value.cellDiffValue).toEqual(diffWords);
    expect(right.indColsDifTracker).toEqual({ "out-b": false });
  });

  // The shared card shows a "float" as a percentage: 19.99 became 1999%.
  it("does not let a card turn a dataset's own number into a percentage", () => {
    renderContent({
      columnConfig: columnConfig.map((col) =>
        col.id === "out-a" ? { ...col, data_type: "float" } : col,
      ),
      row: { ...row, "out-a": { ...row["out-a"], cell_value: "19.99" } },
    });

    const left = cards
      .filter((card) => card.value?.cell_value === "19.99")
      .at(-1);
    expect(left.column).toEqual({ dataType: "integer", headerName: "output" });
  });

  it("lists each dataset's evaluation columns and scores them", () => {
    renderContent();

    const [leftEvals, rightEvals] = grids.map((grid) => grid.rowData);
    expect(leftEvals).toEqual([]);
    expect(rightEvals.map((col) => col.id)).toEqual(["ev-b"]);

    const score = grids[1].columnDefs.find((def) => def.headerName === "Score");
    const cell = score.valueGetter({ data: rightEvals[0] });
    expect(cell).toBe(row["ev-b"]);

    render(<StatusCellRenderer value={cell} />);
    expect(screen.getByText("Passed")).toBeInTheDocument();
  });

  it("opens eval details with the camelCase fields the modal reads", () => {
    renderContent();

    act(() =>
      grids[1].onCellClicked({
        colDef: { headerName: "Description" },
        data: columnConfig[3],
      }),
    );

    expect(modal.props.open).toBe(true);
    expect(modal.props.evalDetail).toMatchObject({
      cellValue: "['Passed']",
      valueInfos: { reason: "polite" },
      cellRowId: "row-b",
      rowId: "row-b",
      sourceId: "metric-src",
      evalId: "ev-b",
      evalName: "tone",
      headerName: "Right set-tone",
    });
  });
});

describe("StatusCellRenderer", () => {
  it("renders a dash for an empty list value", () => {
    render(<StatusCellRenderer value={{ cell_value: "[]" }} />);
    expect(screen.getByText("-")).toBeInTheDocument();
  });

  it("renders the first choice and a count for multi-choice values", () => {
    render(<StatusCellRenderer value={{ cell_value: "['Good', 'Kind']" }} />);
    expect(screen.getByText("Good")).toBeInTheDocument();
    expect(screen.getByText("+1")).toBeInTheDocument();
  });

  // value_infos.output is the evaluator's output (evaluations/engine/
  // formatting.py); a cell without it is read as a score, as before.
  it.each([
    ["3", "choices", "3"],
    ["28.4", "numeric", "28.4"],
    ["0.42", "score", "42%"],
    ["0.42", undefined, "42%"],
  ])("shows %s of the output %s as %s", (cellValue, output, shown) => {
    render(
      <StatusCellRenderer
        value={{
          cell_value: cellValue,
          status: "pass",
          value_infos: { reason: "why", output },
        }}
      />,
    );
    expect(screen.getByText(shown)).toBeInTheDocument();
  });
});
