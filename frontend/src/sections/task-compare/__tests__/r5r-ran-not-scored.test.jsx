import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { palette } from "src/theme/palette";
import { expect, it, vi } from "vitest";
import LaneHeader from "../LaneHeader";
import LanePicker from "../LanePicker";
import RunStrip from "../RunStrip";
import SummaryCard from "../SummaryCard";
import TaskRail, { RAIL_WIDTH, passedOf } from "../TaskRail";
import { resultSummary, summarySentence } from "../storyGrid";
import { dotOf, laneVerdict } from "../workspaceModel";

const unscored = "Ran · not scored";
const didntRun = "Didn't run · not counted";
const trial = {
  trial: 1,
  outcome: "unknown",
  final_answer: "In transit",
  checks: [{ key: "helpfulness", passed: null }],
};
const run = { run_id: "run-1", label: "#1A", name: "Parcel helper" };
const lane = { ...run, kind: "execution", ran_row: true, trials: [trial] };
const theme = createTheme({ palette: palette("light") });
const mount = (ui) => render(<ThemeProvider theme={theme}>{ui}</ThemeProvider>);

it("reports an existing unscored trial as a run without a score", () => {
  for (const outcome of ["unknown", "none", undefined]) {
    expect(
      laneVerdict({ ...lane, trials: [{ ...trial, outcome }] }),
    ).toMatchObject({
      label: unscored,
      pass: 0,
      scored: 0,
    });
  }
  expect(
    laneVerdict({ ...lane, trials: [{ trial: 2, outcome: "infra" }, trial] }),
  ).toMatchObject({ label: unscored, scored: 0 });
});

it("keeps the labels for missing rows, all-infrastructure tries, errors and saved results", () => {
  expect(laneVerdict({ ...lane, ran_row: false }).label).toBe(didntRun);
  expect(laneVerdict({ ...lane, trials: [] }).label).toBe(didntRun);
  expect(laneVerdict({ ...lane, trials: [{ outcome: "infra" }] }).label).toBe(
    didntRun,
  );
  expect(
    laneVerdict({ ...lane, trials: [{ outcome: "error" }] }),
  ).toMatchObject({
    label: "Errored · counted as a fail",
    pass: 0,
    scored: 1,
  });
  expect(laneVerdict({ ...lane, run_id: "legacy:1" }).label).toBe(
    "Saved result · not scored",
  );
});

const mountHeader = () =>
  mount(
    <LaneHeader
      lane={{ ...lane, verdict: laneVerdict(lane) }}
      trial={trial}
      actions={[]}
    />,
  );

it("shows the unscored verdict in the lane header", () => {
  mountHeader();
  expect(screen.getByText(unscored)).toBeVisible();
  expect(screen.queryByText(didntRun)).not.toBeInTheDocument();
});

it("describes the unscored trial in its pip", () => {
  mountHeader();
  expect(
    screen.getByRole("radio", { name: /trial 1 · ran · not scored/i }),
  ).toBeVisible();
});

it("describes the completed unscored run in both summaries", () => {
  const lanes = [
    { ...lane, id: run.run_id, verdict: laneVerdict(lane), trial },
  ];
  const names = new Map([[run.run_id, run.name]]);
  const summary = resultSummary({ lanes, names });
  const sentence = summarySentence({ lanes, names });
  mount(
    <SummaryCard
      summary={summary}
      sentence={sentence}
      lanes={lanes}
      names={names}
    />,
  );
  expect(
    within(screen.getByRole("region", { name: "Summary" })).getByText(
      "Parcel helper ran but was not scored.",
    ),
  ).toBeVisible();
  expect(summary.text).toBe(sentence);
});

const cell = { trials: [null], trace_summary: [{ status: "completed" }] };
const cells = { [run.run_id]: cell };
const runs = [run];
const laneIds = [run.run_id];
const noop = vi.fn();

it("does not infer execution from infrastructure tries or blank matrix slots", () => {
  for (const missing of [
    undefined,
    { trials: ["infra"] },
    { trials: [null] },
    { trials: [null], trace_summary: [{ status: "queued" }] },
    { trials: [null], trace_summary: [{ status: "not_reached" }] },
  ]) {
    expect(dotOf(missing).label).toBe("didn't run");
  }
});

it("excludes the unscored run from the rail's pass tally", () => {
  expect(
    passedOf({ cells: { ...cells, scored: { trials: [1] } } }, [
      ...runs,
      { run_id: "scored" },
    ]),
  ).toMatchObject({ pass: 1, total: 1 });
});

it("names the completed unscored result in the rail and run strip", () => {
  mount(
    <>
      <TaskRail
        rows={[{ row_id: "row", label: "T1", cells }]}
        sets={{ all: ["row"] }}
        rail="all"
        runs={runs}
        laneIds={laneIds}
        width={RAIL_WIDTH}
        onRail={noop}
        onSelectRow={noop}
        onCollapse={noop}
      />
      <RunStrip runs={runs} laneIds={laneIds} cells={cells} onCompare={noop} />
    </>,
  );
  const tasks = within(screen.getByRole("navigation", { name: "Tasks" }));
  expect(
    tasks.getByLabelText(`${run.label} · ${unscored}`),
  ).toBeInTheDocument();
  expect(tasks.getByText(unscored)).toBeVisible();
  expect(tasks.queryByText("not run")).not.toBeInTheDocument();
  expect(
    within(screen.getByTestId("tc-run-strip")).getByLabelText(
      `${run.label} · ${unscored}`,
    ),
  ).toBeInTheDocument();
});

it("shows the unscored result and its trial in the lane picker", () => {
  mount(
    <LanePicker
      runs={runs}
      laneIds={laneIds}
      cells={cells}
      sort="matrix"
      onChange={noop}
      onSort={noop}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: "Lanes" }));
  expect(screen.getByText(unscored)).toBeVisible();
  fireEvent.click(
    screen.getByRole("button", { name: `Trials of ${run.label}` }),
  );
  expect(screen.getByText(/trial 1 · ran · not scored/i)).toBeVisible();
});

it("keeps queued, running, stopped and never-reached trials out of the run-without-score label", () => {
  for (const outcome of ["queued", "running", "stopped", "not_reached"]) {
    expect(
      laneVerdict({ ...lane, trials: [{ trial: 1, outcome }] }).label,
    ).toBe(didntRun);
    expect(
      laneVerdict({
        ...lane,
        trials: [
          { trial: 1, outcome: "infra" },
          { trial: 2, outcome },
        ],
      }).label,
    ).toBe(didntRun);
  }
});

it("counts boolean matrix scores in the rail dot", () => {
  const cell = { trials: [true, null], trace_ids: ["t1", "t2"] };
  expect(dotOf(cell, "#1A")).toMatchObject({
    tone: "pass",
    label: "#1A · 1 of 1 trial passed",
  });
  expect(dotOf({ trials: [true] }, "#1A")).toMatchObject({ tone: "pass" });
  expect(dotOf({ trials: [false] }, "#1A")).toMatchObject({ tone: "fail" });
});
