// The iterate create response is {experiment_id, run_id} only
// (IterateResponseSerializer): the dock bar's `#4 · 1 of 6 tries` reads the
// run's label and size from its R1 row once the poll finds it.
import { describe, expect, it } from "vitest";
import {
  fixCounterText,
  withListedRun,
} from "src/sections/experiment-detail/iterate/iterateStore";

const started = {
  runId: "R4",
  label: "New run",
  labelPending: true,
  attempts: undefined,
  rowsToRun: undefined,
  rowsCarried: undefined,
  trials: 1,
  done: 0,
};
const listed = {
  run_id: "R4",
  label: "#4",
  listed: true,
  status: "Running",
  progress: { total: 6, done: 1, trial_total: 6 },
};

describe("the in-flight run takes what its R1 row knows", () => {
  it("names and sizes a run the create response did not describe", () => {
    const active = withListedRun(started, listed);
    expect(active).toMatchObject({
      label: "#4",
      labelPending: false,
      rowsToRun: 6,
      attempts: 6,
      trials: 1,
      listed: true,
    });
    expect(fixCounterText({ ...active, done: 1 })).toBe(
      "6 rows × 1 try · 1 of 6 tries done",
    );
  });

  it("keeps what the create response did send", () => {
    const sent = {
      ...started,
      label: "#4F",
      labelPending: false,
      attempts: 4,
      rowsToRun: 2,
      trials: 2,
      listed: false,
    };
    expect(withListedRun(sent, listed)).toMatchObject({
      label: "#4F",
      attempts: 4,
      rowsToRun: 2,
      trials: 2,
      listed: false,
    });
  });

  it("waits for the row without inventing one", () => {
    expect(withListedRun(started, null)).toBe(started);
    expect(withListedRun(started, { ...listed, label: null })).toMatchObject({
      label: "New run",
      labelPending: true,
    });
  });
});
