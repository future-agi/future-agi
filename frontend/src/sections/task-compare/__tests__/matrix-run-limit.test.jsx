/* eslint-disable react/prop-types */
// Side by side asked the matrix for the compared runs and the other runs of
// their experiments. The server refuses the whole read when it names more than
// 8 runs, or runs of another dataset version, trial plan or evaluator set
// (DatasetResultsQuerySerializer.validate_runs, _select_population), and then
// the page showed "Couldn't load tasks" and opened no task at all.
import React, { useState } from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { readTaskCompareParams } from "src/sections/common/Analysis/analysisLinks";

const h = vi.hoisted(() => ({ runs: [], asked: [], tasks: [], cache: {} }));

// The server's matrix answer (services/results_matrix.py matrix_results): no
// `title` on a row, one column per run that was read.
const serve = (runIds) => {
  h.asked.push(runIds);
  const key = runIds.join(",");
  if (h.cache[key]) return h.cache[key];
  const groups = new Set(
    runIds.map((id) => h.runs.find((r) => r.run_id === id)?.comparison_group),
  );
  const refused = runIds.length > 8 || groups.size > 1;
  const query = refused
    ? { isError: true, refetch: () => {} }
    : {
        data: {
          rows: ["row-1", "row-2"].map((id, i) => ({
            row_id: id,
            label: String(i + 1),
            expected: { value: null },
            metadata: {},
            group_values: {},
            values: { question: `Question ${i + 1}` },
            source: null,
            cells: Object.fromEntries(
              runIds.map((run, at) => [
                run,
                {
                  trials: [at % 2 ? 1 : 0],
                  trial_numbers: [1],
                  trace_summary: [{ status: "completed" }],
                  scores: {},
                },
              ]),
            ),
          })),
          columns: Object.fromEntries(
            runIds.map((id) => [id, { trials: 1, status: "Completed" }]),
          ),
        },
      };
  h.cache[key] = query;
  return query;
};

vi.mock("src/api/develop/runs", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetRuns: () => h.runsQuery,
}));
vi.mock("src/api/develop/r2", async (importOriginal) => ({
  ...(await importOriginal()),
  useMatrix: ({ runIds }, { enabled }) =>
    enabled && runIds.length ? serve(runIds) : {},
}));
vi.mock("src/api/develop/r3", async (importOriginal) => ({
  ...(await importOriginal()),
  useTaskCompare: (args) => {
    h.tasks.push(args);
    return {};
  },
  useTaskReview: () => ({}),
}));

import useWorkspaceData, {
  LEFT_OUT_NOTE,
  matrixRunIds,
} from "../useWorkspaceData";
import LanePicker from "../LanePicker";
import RunStrip from "../RunStrip";

const theme = createTheme({ palette: palette("light") });
const wrapper = ({ children }) => (
  <ThemeProvider theme={theme}>{children}</ThemeProvider>
);

// A run record as R1 sends it (results_catalog run payload).
const run = (n, group = "same", experiment = "exp-1") => ({
  run_id: `run-${String(n).padStart(2, "0")}`,
  experiment_id: experiment,
  ordinal: n,
  label: `#${n}`,
  name: `Variant ${n}`,
  comparison_group: group,
  created_at: `2026-12-01T00:00:${String(n).padStart(2, "0")}Z`,
});
const idsOf = (runs) => runs.map((r) => r.run_id);

const setRuns = (runs) => {
  h.runs = runs;
  h.runsQuery = { data: { results: runs, baseline: null }, refetch: () => {} };
};
const open = (search, firstRail = "all") => {
  const sp = new URLSearchParams(search);
  const params = readTaskCompareParams(sp);
  const { result } = renderHook(
    () => {
      const [rail, setRail] = useState(firstRail);
      const st = {
        params,
        sp,
        rail,
        view: { align: "milestone" },
        set: (patch) => patch.rail && setRail(patch.rail),
      };
      return {
        ...useWorkspaceData({ datasetId: "ds", st, maxLanes: 4, user: "me" }),
        rail,
      };
    },
    { wrapper },
  );
  return result.current;
};

beforeEach(() => {
  h.asked = [];
  h.tasks = [];
  h.cache = {};
});
afterEach(cleanup);

describe("matrixRunIds", () => {
  const twelve = Array.from({ length: 12 }, (_, i) => run(i + 1));

  it("asks for at most 8 runs, the compared runs first", () => {
    const ids = matrixRunIds({
      lanes: ["run-03", "run-11"],
      others: idsOf(twelve),
      baselineId: "run-11",
      linkIds: ["run-03", "run-11"],
      runs: twelve,
    });
    expect(ids).toHaveLength(8);
    expect(ids.slice(0, 2)).toEqual(["run-11", "run-03"]);
  });

  it("leaves out the runs that don't line up with the baseline", () => {
    const runs = [run(1), run(2), run(3, "failed rows only"), run(4, null)];
    expect(
      matrixRunIds({
        lanes: ["run-01", "run-02"],
        others: idsOf(runs),
        baselineId: "run-01",
        linkIds: ["run-01", "run-02"],
        runs,
      }),
    ).toEqual(["run-01", "run-02"]);
  });

  it("reads the lanes of a link with more than 8 runs, once when it can", () => {
    const link = idsOf(twelve);
    const ask = (lanes) =>
      matrixRunIds({
        lanes,
        others: link,
        baselineId: "run-01",
        linkIds: link,
        runs: twelve,
      });
    // Before the pair is picked, and after it is: the same request.
    expect(ask(["run-01", "run-05"])).toEqual(ask([]));
    const late = ask(["run-01", "run-12"]);
    expect(late).toHaveLength(8);
    expect(late.slice(0, 2)).toEqual(["run-01", "run-12"]);
  });

  it("keeps every run of a small selection, with or without a record", () => {
    expect(
      matrixRunIds({
        lanes: ["b", "a"],
        others: ["a", "b", "c"],
        baselineId: "b",
        linkIds: ["a", "b"],
        runs: [],
      }),
    ).toEqual(["b", "a", "c"]);
  });
});

describe("the workspace opens a task", () => {
  it("when the experiments of the two runs have 10 runs together", () => {
    setRuns([
      ...[1, 2, 3, 4, 5].map((n) => run(n)),
      ...[6, 7, 8, 9, 10].map((n) => run(n, "same", "exp-2")),
    ]);
    const d = open("runs=run-02,run-09&baseline=run-02");
    expect(d.railStatus).toBe("ready");
    expect(d.rowId).toBe("row-1");
    expect(h.tasks.at(-1)).toMatchObject({
      rowId: "row-1",
      runIds: ["run-02", "run-09"],
    });
    // Only the compared runs are read (the server also refuses a read over
    // 20,000 planned tries or 16 MiB); the other eight say nothing about
    // their result.
    h.asked.forEach((ids) => expect(ids).toEqual(["run-02", "run-09"]));
    const unread = d.selectionRuns.filter((r) => r.unread);
    expect(d.selectionRuns).toHaveLength(10);
    expect(unread).toHaveLength(8);
    expect(idsOf(unread)).not.toContain("run-02");
    expect(idsOf(unread)).not.toContain("run-09");
  });

  it("still reads the experiment when the link names one run", () => {
    setRuns([run(1), run(2), run(3)]);
    const all = ["run-01", "run-02", "run-03"];
    open("runs=run-01");
    expect(h.asked.at(-1)).toEqual(all);
    // A production conversation or a classic experiment is no matrix run.
    open("runs=run-01,session:abc");
    expect(h.asked.at(-1)).toEqual(all);
    open("runs=legacy:abc,run-01");
    expect(h.asked.at(-1)).toEqual(all);
  });

  it("when a later run of the experiment covers only the failed rows", () => {
    setRuns([run(1), run(2), run(3, "failed rows only")]);
    const d = open("runs=run-01,run-02&baseline=run-01");
    expect(d.railStatus).toBe("ready");
    expect(d.rowId).toBe("row-1");
    expect(idsOf(d.selectionRuns.filter((r) => r.unread))).toEqual(["run-03"]);
  });

  it("asks the task read for at most 8 runs too", () => {
    const runs = Array.from({ length: 12 }, (_, i) => run(i + 1));
    setRuns(runs);
    open(`runs=${idsOf(runs).join(",")}&row=row-1`);
    expect(h.tasks.length).toBeGreaterThan(0);
    h.tasks.forEach((t) => expect(t.runIds.length).toBeLessThanOrEqual(8));
    h.asked.forEach((ids) => expect(ids.length).toBeLessThanOrEqual(8));
  });
});

describe("a compared run that doesn't line up with the baseline", () => {
  it("is said to be missing from the task list, with and without a row", () => {
    setRuns([run(1), run(2, "another evaluator")]);
    ["", "&row=row-2"].forEach((row) => {
      // The page's own first list when the link names none.
      const d = open(`runs=run-01,run-02&baseline=run-01${row}`, "differ");
      expect(d.laneIds).toEqual(["run-01", "run-02"]);
      expect(h.asked.at(-1)).toEqual(["run-01"]);
      expect(d.rail).toBe("all");
      expect(d.railNote).toBe(LEFT_OUT_NOTE);
    });
  });

  it("is not said when every compared run is in the list", () => {
    setRuns([run(1), run(2), run(3, "another evaluator")]);
    const d = open("runs=run-01,run-02&baseline=run-01", "differ");
    expect(d.rail).toBe("differ");
    expect(d.railNote).toBeNull();
    const session = open("runs=run-01,session:abc&baseline=run-01", "differ");
    expect(session.railNote).not.toBe(LEFT_OUT_NOTE);
  });
});

describe("a run the matrix didn't read", () => {
  const runs = [
    { ...run(1), unread: false },
    { ...run(2), unread: true },
  ];
  const cells = { "run-01": { trials: [1] } };

  it("is not called a run that didn't run in the lane picker", () => {
    render(
      <LanePicker
        runs={runs}
        laneIds={["run-01"]}
        cells={cells}
        onChange={() => {}}
        sort="matrix"
        onSort={() => {}}
      />,
      { wrapper },
    );
    fireEvent.click(screen.getByRole("button", { name: "Lanes" }));
    expect(screen.getByText("Variant 2")).toBeInTheDocument();
    expect(screen.getByText("1 of 1 trial passed")).toBeInTheDocument();
    expect(screen.queryByText("didn't run")).toBeNull();
  });

  it("has no dot in the strip of the link's runs", () => {
    const { container } = render(
      <RunStrip
        runs={runs}
        laneIds={["run-01"]}
        cells={cells}
        onCompare={() => {}}
      />,
      { wrapper },
    );
    const dots = (id) =>
      container.querySelectorAll(`[data-strip-run="${id}"] [data-tone]`);
    expect(dots("run-01")).toHaveLength(1);
    expect(dots("run-02")).toHaveLength(0);
  });
});
