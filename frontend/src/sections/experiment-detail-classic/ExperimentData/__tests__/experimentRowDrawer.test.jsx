import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import {
  buildExperimentRow,
  evalColumnFor,
  previewText,
} from "../experimentRowModel";
import ClassicDrawerContent from "../ExperimentDetailDrawerContent";
import SingleDrawerContent from "src/sections/experiment-detail/ExperimentData/ExperimentDetailDrawerContent";

vi.mock("react-router", async (orig) => ({
  ...(await orig()),
  useParams: () => ({ experimentId: "exp-1" }),
}));

// Three text setups in one experiment group (grid order B-model, A-model,
// C-model), two dataset inputs and one eval per setup.
const group = { id: "g1", origin: "Experiment", name: "p1" };
const setupCol = (id, name, ds) => ({
  id,
  name,
  origin_type: "experiment",
  group,
  data_type: "text",
  dataset_id: ds,
});
const evalCol = (id, ds) => ({
  id,
  name: `is_concise-${ds}`,
  origin_type: "evaluation",
  group: { id: "e1", origin: "Evaluation", name: "is_concise" },
  data_type: "boolean",
  dataset_id: ds,
});
const columnConfig = [
  setupCol("o1", "gpt-4o", "d1"),
  setupCol("o2", "claude", "d2"),
  setupCol("o3", "sonic-3", "d3"),
  {
    id: "i1",
    name: "question",
    origin_type: "OTHERS",
    group: { id: "gi1", origin: "Dataset" },
    data_type: "text",
  },
  {
    id: "i2",
    name: "age",
    origin_type: "OTHERS",
    group: { id: "gi2", origin: "Dataset" },
    data_type: "text",
  },
  evalCol("v1", "d1"),
  { ...evalCol("v1r", "d1"), name: "is_concise-d1-reason" },
  evalCol("v2", "d2"),
  evalCol("v3", "d3"),
];
const row = {
  row_id: "row-1",
  index: 0,
  o1: { cell_value: "Answer one", status: "completed" },
  o2: { cell_value: "Answer two", status: "completed" },
  o3: { cell_value: "Answer three", status: "completed" },
  i1: { cell_value: "What is term life?" },
  i2: { cell_value: "28" },
  v1: { cell_value: "Passed", status: "completed" },
  v2: { cell_value: "Failed", status: "completed" },
  v3: { cell_value: "Passed", status: "completed" },
};

describe("buildExperimentRow", () => {
  it("splits inputs from setups and letters setups in grid order", () => {
    const { inputs, setups, evalNames } = buildExperimentRow(columnConfig);
    expect(inputs.map((c) => c.name)).toEqual(["question", "age"]);
    expect(setups.map((s) => [s.letter, s.col.name])).toEqual([
      ["A", "gpt-4o"],
      ["B", "claude"],
      ["C", "sonic-3"],
    ]);
    // Same palette as the grid's header letter (A → 0).
    expect(setups.map((s) => s.paletteIndex)).toEqual([0, 1, 2]);
    expect(evalNames).toEqual(["is_concise"]);
  });

  it("leaves the base column unlettered", () => {
    const base = {
      id: "b",
      name: "expected",
      is_base_column: true,
      group: { id: "gb", origin: "Dataset" },
    };
    const { setups } = buildExperimentRow([base, ...columnConfig]);
    expect(setups[0]).toMatchObject({ isBase: true, letter: "" });
    expect(setups[1].letter).toBe("A");
  });

  it("matches each setup to its own eval, not reasons", () => {
    const [a] = buildExperimentRow(columnConfig).setups;
    expect(evalColumnFor(columnConfig, a.col, "is_concise").id).toBe("v1");
  });

  it("previews diff arrays as their kept text", () => {
    expect(
      previewText({
        cell_value: [
          { text: "kept", status: "default" },
          { text: "gone", status: "removed" },
          { text: "new", status: "added" },
        ],
      }),
    ).toBe("kept new");
    expect(previewText({ cell_value: { a: 1 } })).toBe('{"a":1}');
  });
});

// Both drawer copies (classic grid, single-experiment view) share the layout.
describe.each([
  ["classic", ClassicDrawerContent],
  ["single experiment", SingleDrawerContent],
])("Experiment row drawer (%s)", (_name, ExperimentDetailDrawerContent) => {
  const renderDrawer = (props = {}) =>
    render(
      <ExperimentDetailDrawerContent
        onClose={vi.fn()}
        row={row}
        columnConfig={columnConfig}
        showDiff={false}
        setShowDiff={vi.fn()}
        handleToggleDiff={vi.fn()}
        nextRowId={false}
        prevRowId={false}
        handleFetchNextRow={vi.fn()}
        handleFetchPrevRow={vi.fn()}
        isPending={false}
        {...props}
      />,
    );

  it("shows every setup with its output and score in one table", () => {
    renderDrawer();
    const table = screen.getByTestId("experiment-row-results");
    const rows = within(table).getAllByTestId("experiment-row-setup");
    expect(rows).toHaveLength(3);
    expect(within(rows[0]).getByText("A")).toBeInTheDocument();
    expect(within(rows[0]).getByText("Answer one")).toBeInTheDocument();
    expect(within(rows[1]).getByText("Failed")).toBeInTheDocument();
    expect(screen.getByText("Row 1")).toBeInTheDocument();
  });

  it("keeps inputs folded until opened", () => {
    renderDrawer();
    expect(screen.getByText("2 fields")).toBeInTheDocument();
    expect(screen.queryByText("What is term life?")).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("experiment-row-inputs-toggle"));
    expect(screen.getByText("What is term life?")).toBeInTheDocument();
  });

  it("expands a setup to its full output", () => {
    renderDrawer();
    expect(screen.queryByTestId("experiment-row-detail")).toBeNull();
    fireEvent.click(screen.getAllByTestId("experiment-row-setup")[0]);
    expect(screen.getByTestId("experiment-row-detail")).toBeInTheDocument();
  });

  it("opens an eval's details from its score, without expanding", () => {
    renderDrawer();
    fireEvent.click(
      screen.getByRole("button", { name: "is_concise details for gpt-4o" }),
    );
    expect(screen.queryByTestId("experiment-row-detail")).toBeNull();
    expect(screen.getByText("Explanation")).toBeInTheDocument();
  });

  it("pages rows with J and K", () => {
    const next = vi.fn();
    const prev = vi.fn();
    renderDrawer({ handleFetchNextRow: next, handleFetchPrevRow: prev });
    fireEvent.keyDown(window, { key: "j" });
    fireEvent.keyDown(window, { key: "k" });
    expect(next).toHaveBeenCalledTimes(1);
    expect(prev).toHaveBeenCalledTimes(1);
  });

  it("doesn't page past the last row", () => {
    const next = vi.fn();
    renderDrawer({ handleFetchNextRow: next, nextRowId: true });
    fireEvent.keyDown(window, { key: "j" });
    expect(next).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Next row" })).toBeDisabled();
  });
});

// Expanding never repeats what the row already shows: audio's player is
// in the row, so an audio setup expands to its evals' reasons only.
describe("Experiment row drawer — what a setup expands to", () => {
  const audio = { ...setupCol("a1", "sonic-3", "d9"), data_type: "audio" };
  const reason = {
    ...evalCol("v9r", "d9"),
    name: "is_concise-sonic-3-reason",
  };
  const renderWith = (cols, cellRow) =>
    render(
      <ClassicDrawerContent
        onClose={vi.fn()}
        row={cellRow}
        columnConfig={cols}
        showDiff={false}
        setShowDiff={vi.fn()}
        handleToggleDiff={vi.fn()}
        isPending={false}
      />,
    );

  it("shows an audio setup's reasons, not a second player", () => {
    renderWith([audio, evalCol("v9", "d9"), reason], {
      row_id: "r",
      a1: { cell_value: "https://x.test/a.mp3" },
      v9: { cell_value: "Passed" },
      v9r: { cell_value: "Short and direct." },
    });
    fireEvent.click(screen.getByTestId("experiment-row-setup"));
    const detail = screen.getByTestId("experiment-row-detail");
    expect(within(detail).getByText("Short and direct.")).toBeInTheDocument();
    expect(detail.querySelector("[data-audio-cell]")).toBeNull();
    expect(screen.getAllByRole("button", { name: /Play/ })).toHaveLength(1);
  });

  it("doesn't expand an audio setup with no reasons", () => {
    renderWith([audio, evalCol("v9", "d9")], {
      row_id: "r",
      a1: { cell_value: "https://x.test/a.mp3" },
      v9: { cell_value: "Passed" },
    });
    const setup = screen.getByTestId("experiment-row-setup");
    expect(setup).not.toHaveAttribute("aria-expanded");
    fireEvent.click(setup);
    expect(screen.queryByTestId("experiment-row-detail")).toBeNull();
  });
});
