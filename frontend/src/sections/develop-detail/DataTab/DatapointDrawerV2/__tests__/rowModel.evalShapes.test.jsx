// The row panel's evals in the shapes the server sends:
// - columns: get-dataset-detail `column_config` (develop_dataset.py);
// - cells: get-row-data (`value` as text, `value_infos` parsed), checked by
//   test_eval_shapes_the_row_panel_reads in test_dataset_row_navigation.py;
// - evals: get_evals_list items (build_user_eval_list_items): `output_type`
//   is "pass_fail" for a template that has none stored, and there is no
//   direction and no pass mark.
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

vi.mock("../ErrorLocalizationSection", () => ({
  default: () => <div data-testid="possible-error" />,
}));

import { buildRowModel, evalVerdict } from "../rowModel";
import EvalChip from "../EvalChip";
import EvalDetail from "../EvalDetail";
import OutputCard from "../OutputCard";

const METRIC = "11111111-1111-4111-8111-111111111111";
const PROMPT = {
  id: "col-prompt",
  name: "Reply",
  data_type: "text",
  origin_type: "run_prompt",
  source_id: "22222222-2222-4222-8222-222222222222",
  metadata: { run_prompt: false, run_prompt_id: [] },
};
const evalColumn = (data_type, over = {}) => ({
  id: "col-eval",
  name: "Tone",
  data_type,
  origin_type: "evaluation",
  source_id: METRIC,
  metadata: { run_prompt: false, run_prompt_id: [] },
  ...over,
});
const evalItem = (over = {}) => ({
  id: METRIC,
  name: "Tone",
  eval_type: "llm",
  template_type: "single",
  output_type: "pass_fail",
  mapping: { text: "col-in" },
  config: { mapping: { text: "col-in" } },
  model: "",
  ...over,
});
const cellOf = (cell_value, value_infos = {}, status = "pass") => ({
  cell_id: "cell-1",
  cell_value,
  metadata: { response_time_ms: null, token_count: null, annotation: null },
  status,
  value_infos,
  feedback_info: null,
});
const readEval = (column, cell, item = evalItem()) =>
  buildRowModel([column], { row_id: "r1", [column.id]: cell }, [item]).evals[0];

const theme = createTheme({ palette: palette("light") });
const show = (ui) => render(<ThemeProvider theme={theme}>{ui}</ThemeProvider>);
afterEach(cleanup);

describe("an eval's result", () => {
  it.each([
    ["one choice", "['Polite']", "Polite"],
    ["many choices", "['Polite', 'Neutral']", "Polite, Neutral"],
    ["a numeric choice", "['4']", "4"],
    ["a yes or no choice", "['No']", "No"],
    ["a plain choice", "Polite", "Polite"],
    ["a scored choice", "{'score': 0.5, 'choice': 'Neutral'}", "Neutral"],
    [
      "scored choices",
      "{'score': 0.5, 'choices': ['Neutral', 'Rude']}",
      "Neutral, Rude",
    ],
  ])("%s is shown, neither good nor bad", (_name, stored, display) => {
    const shown = { status: "neutral", value: null, display };
    const ran = cellOf(stored, { output: "choices" });
    expect(readEval(evalColumn("array"), ran).verdict).toEqual(shown);
    // Older cells: only the column says what they are.
    expect(readEval(evalColumn("array"), cellOf(stored)).verdict).toEqual(
      shown,
    );
  });

  it("a scored choice in a score column shows the choice", () => {
    const cell = cellOf("{'score': 0.5, 'choice': 'Neutral'}", {
      output: "score",
    });
    expect(readEval(evalColumn("float"), cell).verdict.display).toBe("Neutral");
  });

  it.each([
    ["0.41", "0.41"],
    ["0.62", "0.62"],
    ["37", "37"],
  ])(
    "a score of %s is no Pass or Fail when the template has no type",
    (stored, display) => {
      const shown = { status: "neutral", value: Number(stored), display };
      ["score", "numeric", undefined].forEach((output) => {
        const cell = cellOf(stored, output ? { output } : {});
        expect(readEval(evalColumn("float"), cell).verdict).toEqual(shown);
      });
    },
  );

  it.each([
    // fid_score, clip_score and the like: four decimals, as in the grid.
    ["0.0042", "0.0042"],
    ["-0.0042", "-0.0042"],
    ["37.123456789", "37.1235"],
    ["1.5", "1.5"],
    ["0.01", "0.01"],
    ["0", "0.00"],
    ["1", "1.00"],
  ])("a numeric result of %s reads %s", (stored, display) => {
    const cell = cellOf(stored, { output: "numeric" });
    expect(readEval(evalColumn("float"), cell).verdict).toEqual({
      status: "neutral",
      value: Number(stored),
      display,
    });
  });

  it("the cell's own output wins over a stale column type", () => {
    const cell = cellOf("0.41", { output: "score" });
    expect(readEval(evalColumn("boolean"), cell).verdict).toMatchObject({
      status: "neutral",
      display: "0.41",
    });
  });

  it("Pass / Fail keeps its verdict, with or without the cell's output", () => {
    [{ output: "Pass/Fail" }, {}].forEach((infos) => {
      const read = (v) =>
        readEval(evalColumn("boolean"), cellOf(v, infos)).verdict;
      expect(read("Passed")).toMatchObject({ status: "pass", display: "Pass" });
      expect(read("Failed")).toMatchObject({ status: "fail", display: "Fail" });
      // A row the eval skipped.
      expect(read("N/A")).toMatchObject({ status: "neutral", display: "N/A" });
    });
  });

  it("a text result and a composite without a combined score show", () => {
    expect(
      readEval(evalColumn("text"), cellOf("Too short.", { output: "reason" }))
        .verdict.display,
    ).toBe("Too short.");
    expect(
      readEval(evalColumn("text"), cellOf("[Tone] (score: 0.90, weight: 1.0)"))
        .verdict.display,
    ).toBe("[Tone] (score: 0.90, weight: 1.0)");
  });

  it("only an empty result is Not scored", () => {
    ["", null, "[]"].forEach((v) =>
      ["array", "float", "boolean", "text"].forEach((type) =>
        expect(readEval(evalColumn(type), cellOf(v)).verdict).toEqual({
          status: "empty",
          value: null,
          display: "Not scored",
        }),
      ),
    );
  });

  it("a long result is cut in the chip and whole on hover", () => {
    const text = "A long reason that would not fit in one line of the panel.";
    show(
      <EvalChip
        name="Tone"
        verdict={evalVerdict({ cell_value: text }, { kind: "choices" })}
      />,
    );
    expect(screen.getByTitle(text)).toHaveTextContent(text);
  });
});

describe("an optimization's columns", () => {
  const optimised = (which) => ({
    id: `col-${which}`,
    name: `Shorter-gpt-4o-${which}-prompt`,
    data_type: "text",
    origin_type: "optimisation",
    source_id: "33333333-3333-4333-8333-333333333333",
    metadata: { run_prompt: false, run_prompt_id: [] },
  });
  // The server cuts "<optimization>-sourceid-<metric>" to the metric's id.
  const optimisedEval = (which) =>
    evalColumn("boolean", {
      id: `col-eval-${which}`,
      name: `Tone-Shorter-gpt-4o-${which}-prompt`,
      origin_type: "optimisation_evaluation",
      metadata: { run_prompt: true, run_prompt_id: [PROMPT.id] },
    });
  const reasonColumn = {
    id: "col-reason",
    name: "Tone-reason",
    data_type: "text",
    origin_type: "evaluation_reason",
    source_id: METRIC,
  };
  const columns = [
    PROMPT,
    evalColumn("boolean", { metadata: { run_prompt_id: [PROMPT.id] } }),
    reasonColumn,
    optimised("old"),
    optimised("new"),
    optimisedEval("old"),
    optimisedEval("new"),
  ];
  const row = {
    row_id: "r1",
    "col-prompt": cellOf("Hello"),
    "col-eval": cellOf("Failed", { output: "Pass/Fail" }),
    "col-reason": cellOf("Rude."),
    "col-old": cellOf("Hi"),
    "col-new": cellOf("Hi there"),
    "col-eval-old": cellOf("Failed", { output: "Pass/Fail", reason: "Curt." }),
    "col-eval-new": cellOf("Passed", { output: "Pass/Fail" }),
  };

  it("are listed, their evals apart from the dataset's own", () => {
    const model = buildRowModel(columns, row, [
      evalItem({ mapping: { text: PROMPT.id } }),
    ]);
    expect(model.outputs.map((o) => o.column.name)).toEqual([
      "Reply",
      "Shorter-gpt-4o-old-prompt",
      "Shorter-gpt-4o-new-prompt",
    ]);
    // The original answer keeps its own eval only.
    expect(model.outputs[0].evals.map((e) => e.column.name)).toEqual(["Tone"]);
    expect(model.outputs[0].evals[0].reason).toBe("Rude.");
    expect(
      model.evals.map((e) => [e.column.name, e.verdict.display, e.reason]),
    ).toEqual([
      ["Tone-Shorter-gpt-4o-old-prompt", "Fail", "Curt."],
      ["Tone-Shorter-gpt-4o-new-prompt", "Pass", null],
    ]);
  });

  it.each([
    ["optimisation", /^Optimization/],
    ["experiment", /^Experiment/],
  ])("%s: the card offers no re-run", (origin_type, label) => {
    const column = { ...optimised("new"), origin_type };
    const cell = cellOf("", { reason: "Model error" }, "error");
    const [output] = buildRowModel([column], { [column.id]: cell }).outputs;
    show(
      <OutputCard
        output={output}
        row={row}
        mode="formatted"
        diffOn={false}
        expectedOptions={[]}
        onCompareWith={() => {}}
        onToggleEval={() => {}}
        onRerun={() => {}}
        canEdit
      />,
    );
    expect(screen.getByText(label)).toBeInTheDocument();
    expect(screen.getByText("Model error")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /re-run/i })).toBeNull();
  });
});

describe("EvalDetail", () => {
  const detail = (ev, props = {}) =>
    show(<EvalDetail ev={ev} row={{ row_id: "r1" }} canEdit {...props} />);
  const possibleError = () => screen.queryByTestId("possible-error");

  it.each([
    ["a score", "float", "0.41", { output: "score" }],
    ["a choice", "array", "['Rude']", { output: "choices" }],
    ["a Fail", "boolean", "Failed", { output: "Pass/Fail" }],
  ])("%s has Possible error", (_name, type, value, infos) => {
    detail(readEval(evalColumn(type), cellOf(value, infos)));
    expect(possibleError()).toBeInTheDocument();
  });

  it("not where the server never localizes", () => {
    const score = evalColumn("float");
    const cell = cellOf("0.41", { output: "score" });
    const composite = cellOf("0.41", { composite_id: "t1" });
    const none = [
      readEval(score, cell, evalItem({ eval_type: "code" })),
      readEval(score, cell, evalItem({ template_type: "composite" })),
      // The eval list has not answered: the cell says it is a composite.
      { ...readEval(score, composite), meta: null },
      readEval(evalColumn("boolean"), cellOf("Passed")),
      readEval(score, cellOf(null)),
      readEval(score, cellOf("0.41", {}, "running")),
      readEval(score, cellOf("error", { reason: "No key" }, "error")),
      readEval(
        evalColumn("float", { origin_type: "optimisation_evaluation" }),
        cell,
      ),
    ];
    none.forEach((ev) => {
      detail(ev);
      expect(possibleError()).toBeNull();
      cleanup();
    });
  });

  it("says a direction only when the server does", () => {
    const cell = cellOf("0.41", { output: "score", reason: "Because." });
    detail(readEval(evalColumn("float"), cell));
    expect(screen.queryByText(/is better/)).toBeNull();
    cleanup();
    detail(
      readEval(
        evalColumn("float"),
        cell,
        evalItem({ higher_is_better: false }),
      ),
    );
    expect(screen.getByText(/Lower is better/)).toBeInTheDocument();
  });

  // CompositeEvaluationRunner._write_cell with CompositeChildResult parts.
  const composite = {
    composite_id: "44444444-4444-4444-8444-444444444444",
    aggregation_enabled: true,
    aggregate_score: 0.7,
    aggregate_pass: true,
    aggregation_function: "weighted_avg",
    summary: "[Tone] (score: 0.90, weight: 1.0)\nWarm and polite.",
    children: [
      {
        child_id: "c1",
        child_name: "Tone",
        order: 0,
        score: 0.9,
        output: 0.9,
        reason: "Warm and polite.",
        output_type: "percentage",
        status: "completed",
        error: null,
        log_id: null,
        weight: 1,
        error_localizer_result: null,
      },
      {
        child_id: "c2",
        child_name: "Length",
        order: 1,
        score: null,
        output: null,
        reason: null,
        output_type: null,
        status: "failed",
        error: "No input",
        log_id: null,
        weight: 1,
        error_localizer_result: null,
      },
    ],
  };

  it("a composite lists the score and the reason of each part", () => {
    const ev = readEval(
      evalColumn("float"),
      cellOf("0.7000", composite),
      evalItem({ template_type: "composite" }),
    );
    expect(ev.verdict).toMatchObject({ status: "neutral", display: "0.70" });
    detail(ev);
    // The eval's own name, then the part's.
    expect(screen.getAllByText("Tone")).toHaveLength(2);
    expect(screen.getByText("0.900")).toBeInTheDocument();
    expect(screen.getByText("Warm and polite.")).toBeInTheDocument();
    expect(screen.getByText("Length")).toBeInTheDocument();
    expect(screen.getByText("Error: No input")).toBeInTheDocument();
    expect(screen.getByText("1/2 completed")).toBeInTheDocument();
    expect(screen.getByText("1 failed")).toBeInTheDocument();
    expect(possibleError()).toBeNull();
  });

  it("a composite without parts says its summary", () => {
    detail(
      readEval(
        evalColumn("float"),
        cellOf("0.7000", { ...composite, children: [] }),
      ),
    );
    expect(screen.getByText(/Warm and polite/)).toBeInTheDocument();
    expect(screen.queryByText(/gave no reason/)).toBeNull();
  });

  it("Improve prompt is for a Run Prompt output only", () => {
    const ev = readEval(evalColumn("boolean"), cellOf("Failed"));
    const improve = () =>
      screen.queryByRole("button", { name: "Improve prompt" });
    detail(ev, { output: { column: PROMPT } });
    expect(improve()).toBeInTheDocument();
    cleanup();
    detail(ev, { output: { column: { ...PROMPT, origin_type: "api_call" } } });
    expect(improve()).toBeNull();
  });
});
