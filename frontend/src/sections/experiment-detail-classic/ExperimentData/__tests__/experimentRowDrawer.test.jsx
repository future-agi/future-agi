import React from "react";
import { describe, expect, it, vi } from "vitest";
import { Drawer, Radio } from "@mui/material";
import {
  createTheme,
  decomposeColor,
  getContrastRatio,
  recomposeColor,
} from "@mui/material/styles";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import {
  buildExperimentRow,
  evalColumnFor,
  previewText,
  cellMetrics,
  formatMetrics,
  isReasonColumn,
} from "../experimentRowModel";
import { letterBadgeSx } from "../letterBadgeSx";
import ClassicDrawerContent from "../ExperimentDetailDrawerContent";
import SingleDrawerContent from "src/sections/experiment-detail/ExperimentData/ExperimentDetailDrawerContent";

vi.mock("react-router", async (orig) => ({
  ...(await orig()),
  useParams: () => ({ experimentId: "exp-1" }),
}));

// Three text setups in one experiment group, listed out of name order,
// two dataset inputs and one eval per setup. The grid letters a group's
// columns by name: claude A, gpt-4o B, sonic-3 C.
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
  o1: {
    cell_value: "Answer one",
    status: "completed",
    metadata: {
      response_time_ms: 1498,
      token_count: 190,
      cost: { total_cost: 0.0022 },
      cell_metadata: { usage: { prompt_tokens: 16, completion_tokens: 174 } },
    },
  },
  o2: { cell_value: "Answer two", status: "completed" },
  o3: { cell_value: "Answer three", status: "completed" },
  i1: { cell_value: "What is term life?" },
  i2: { cell_value: "28" },
  v1: {
    cell_value: "Passed",
    status: "completed",
    metadata: {
      response_time_ms: 142782,
      token_count: 15218,
      cost: { total_cost: 0.005992 },
    },
  },
  v2: { cell_value: "Failed", status: "completed" },
  v3: { cell_value: "Passed", status: "completed" },
};

describe("buildExperimentRow", () => {
  it("splits inputs from setups and letters setups as the grid does", () => {
    const { inputs, setups, evalNames } = buildExperimentRow(columnConfig);
    expect(inputs.map((c) => c.name)).toEqual(["question", "age"]);
    expect(setups.map((s) => [s.letter, s.col.name])).toEqual([
      ["A", "claude"],
      ["B", "gpt-4o"],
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
    const gpt = buildExperimentRow(columnConfig).setups.find(
      (s) => s.col.name === "gpt-4o",
    );
    expect(evalColumnFor(columnConfig, gpt.col, "is_concise").id).toBe("v1");
  });

  it("keeps a setup whose model name contains -reason", () => {
    const cols = [
      setupCol("o1", "gpt-4o", "d1"),
      setupCol("o4", "experiment-deepseek-reasoner", "d4"),
      evalCol("v4", "d4"),
      {
        ...evalCol("v4r", "d4"),
        name: "is_concise-experiment-deepseek-reasoner-reason",
      },
    ];
    const { setups } = buildExperimentRow(cols);
    expect(setups.map((s) => s.col.name)).toEqual([
      "experiment-deepseek-reasoner",
      "gpt-4o",
    ]);
    expect(isReasonColumn(cols[1])).toBe(false);
    expect(isReasonColumn(cols[2])).toBe(false);
    expect(isReasonColumn(cols[3])).toBe(true);
    expect(
      isReasonColumn({ name: "x", origin_type: "evaluation_reason" }),
    ).toBe(true);
    expect(evalColumnFor(cols, setups[0].col, "is_concise").id).toBe("v4");
  });

  it("continues the letters across experiment groups, like the grid", () => {
    const g2 = { id: "g2", origin: "Experiment", name: "p2" };
    const cols = [
      ...columnConfig,
      { ...setupCol("p2a", "mistral", "d5"), group: g2 },
      { ...setupCol("p2b", "llama", "d6"), group: g2 },
    ];
    const { setups } = buildExperimentRow(cols);
    expect(setups.map((s) => [s.groupName, s.letter, s.col.name])).toEqual([
      ["p1", "A", "claude"],
      ["p1", "B", "gpt-4o"],
      ["p1", "C", "sonic-3"],
      ["p2", "D", "llama"],
      ["p2", "E", "mistral"],
    ]);
  });

  it("keeps an agent's steps in the API's order", () => {
    const ga = { id: "ga", origin: "Experiment", name: "agent" };
    const step = (id, name, extra = {}) => ({
      ...setupCol(id, name, "da"),
      group: ga,
      is_agent: true,
      ...extra,
    });
    const cols = [
      step("s1", "retrieve"),
      step("s2", "draft"),
      step("s3", "answer", { is_final: true }),
    ];
    const { setups } = buildExperimentRow(cols);
    expect(setups).toHaveLength(1);
    expect(setups[0].col.name).toBe("answer");
    expect(setups[0].col.agentGroupedColumns.map((c) => c.name)).toEqual([
      "retrieve",
      "draft",
      "answer",
    ]);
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
    expect(within(rows[0]).getByText("Answer two")).toBeInTheDocument();
    expect(within(rows[0]).getByText("Failed")).toBeInTheDocument();
    expect(within(rows[1]).getByText("Answer one")).toBeInTheDocument();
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

  it("expands a setup from a focusable button", () => {
    renderDrawer();
    const toggle = screen.getByRole("button", { name: "Expand gpt-4o" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle.tabIndex).toBe(0);
    fireEvent.click(toggle);
    expect(
      screen.getByRole("button", { name: "Collapse gpt-4o" }),
    ).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("experiment-row-detail")).toBeInTheDocument();
  });

  // jsdom has no layout: fake one where only the listed texts overflow.
  const withLayout = (overflowing, fn) => {
    const proto = HTMLElement.prototype;
    const saved = ["scrollHeight", "clientHeight"].map((k) => [
      k,
      Object.getOwnPropertyDescriptor(proto, k),
    ]);
    Object.defineProperty(proto, "clientHeight", {
      configurable: true,
      get: () => 60,
    });
    Object.defineProperty(proto, "scrollHeight", {
      configurable: true,
      get() {
        return overflowing.includes(this.textContent) ? 120 : 60;
      },
    });
    try {
      fn();
    } finally {
      for (const [k, d] of saved) {
        if (d) Object.defineProperty(proto, k, d);
        else delete proto[k];
      }
    }
  };

  it("offers Show all only when an input is actually cut off", () => {
    // Short in characters but cut at three lines (e.g. Chinese text).
    const cut = "汉".repeat(228);
    // Long in characters but fits.
    const fits = "word ".repeat(52).trim();
    withLayout([cut], () => {
      renderDrawer({
        row: { ...row, i1: { cell_value: cut }, i2: { cell_value: fits } },
      });
      fireEvent.click(screen.getByTestId("experiment-row-inputs-toggle"));
      const more = screen.getAllByTestId("experiment-row-input-more");
      expect(more).toHaveLength(1);
      expect(more[0]).toHaveTextContent("Show all");
      fireEvent.click(more[0]);
      expect(more[0]).toHaveTextContent("Show less");
      expect(more[0]).toHaveAttribute("aria-expanded", "true");
    });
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

  it("leaves J and arrows to a drawer opened over it, and arrows to radios", () => {
    const next = vi.fn();
    const { rerender } = render(
      <Drawer open anchor="right">
        <ExperimentDetailDrawerContent
          onClose={vi.fn()}
          row={row}
          columnConfig={columnConfig}
          showDiff={false}
          setShowDiff={vi.fn()}
          handleToggleDiff={vi.fn()}
          handleFetchNextRow={next}
          handleFetchPrevRow={vi.fn()}
          isPending={false}
        />
      </Drawer>,
    );
    // Its own drawer doesn't count as an overlay.
    fireEvent.keyDown(window, { key: "j" });
    expect(next).toHaveBeenCalledTimes(1);
    // ↓ on a radio moves the radio, not the row.
    const radio = document.createElement("input");
    radio.type = "radio";
    document.body.appendChild(radio);
    fireEvent.keyDown(radio, { key: "ArrowDown" });
    expect(next).toHaveBeenCalledTimes(1);
    radio.remove();

    // An Add feedback drawer opened on top owns the keys.
    rerender(
      <>
        <Drawer open anchor="right">
          <ExperimentDetailDrawerContent
            onClose={vi.fn()}
            row={row}
            columnConfig={columnConfig}
            showDiff={false}
            setShowDiff={vi.fn()}
            handleToggleDiff={vi.fn()}
            handleFetchNextRow={next}
            handleFetchPrevRow={vi.fn()}
            isPending={false}
          />
        </Drawer>
        <Drawer open anchor="right">
          <Radio inputProps={{ "aria-label": "Good" }} />
        </Drawer>
      </>,
    );
    fireEvent.keyDown(window, { key: "j" });
    fireEvent.keyDown(screen.getByLabelText("Good"), { key: "ArrowDown" });
    expect(next).toHaveBeenCalledTimes(1);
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

describe("row metrics", () => {
  it("formats latency, tokens and cost compactly", () => {
    expect(formatMetrics(cellMetrics(row.o1))).toBe(
      "1.5 s · 190 tok · $0.0022",
    );
    expect(formatMetrics(cellMetrics(row.v1))).toBe(
      "143 s · 15,218 tok · $0.005992",
    );
    // Tiny costs print as dollars, never in exponent form.
    expect(formatMetrics({ cost: 0.0000005 })).not.toMatch(/e-/);
    expect(formatMetrics({ ms: 850, tokens: null, cost: 1.234 })).toBe(
      "850 ms · $1.234",
    );
  });

  it("reads the nested cell_metadata, and leaves out what is 0", () => {
    const m = cellMetrics({
      metadata: {
        cell_metadata: {
          response_time: 300,
          usage: { total_tokens: 12 },
          cost: { total_cost: 0 },
        },
      },
    });
    expect(formatMetrics(m)).toBe("300 ms · 12 tok");
  });

  it("is empty when nothing was recorded", () => {
    expect(formatMetrics(cellMetrics({ cell_value: "x" }))).toBe("");
    // The rows API sends 0 for a cell with no metrics.
    expect(
      formatMetrics(
        cellMetrics({
          metadata: {
            response_time_ms: 0,
            token_count: 0,
            cost: { total_cost: 0 },
          },
        }),
      ),
    ).toBe("");
  });

  it("shows under the output that has them, and in the eval's details", () => {
    render(
      <ClassicDrawerContent
        onClose={vi.fn()}
        row={row}
        columnConfig={columnConfig}
        showDiff={false}
        setShowDiff={vi.fn()}
        handleToggleDiff={vi.fn()}
        isPending={false}
      />,
    );
    const lines = screen.getAllByTestId("experiment-row-metrics");
    expect(lines).toHaveLength(1);
    expect(lines[0]).toHaveTextContent("1.5 s · 190 tok · $0.0022");
    expect(lines[0]).toHaveAttribute("title", "16 input · 174 output tokens");
    fireEvent.click(
      screen.getByRole("button", { name: "is_concise details for gpt-4o" }),
    );
    expect(screen.getByTestId("eval-detail-metrics")).toHaveTextContent(
      "143 s · 15,218 tok · $0.005992",
    );
  });
});

// The letter on its 14% tint must reach 4.5:1 in light mode (10-11px text).
describe("setup letter contrast", () => {
  const over = (fg, a, bg) => {
    const f = decomposeColor(fg).values;
    const b = decomposeColor(bg).values;
    return recomposeColor({
      type: "rgb",
      values: f.map((v, i) => Math.round(v * a + b[i] * (1 - a))),
    });
  };
  it.each([0, 1, 2, 3, 4])("palette %i reads at 4.5:1 in light mode", (i) => {
    const theme = createTheme({ palette: { mode: "light" } });
    const sx = letterBadgeSx(i);
    const text = sx.color(theme);
    const tint = decomposeColor(sx.bgcolor);
    const base = recomposeColor({
      type: "rgb",
      values: tint.values.slice(0, 3),
    });
    const bg = over(base, tint.values[3], "#ffffff");
    expect(getContrastRatio(text, bg)).toBeGreaterThanOrEqual(4.5);
  });
});
