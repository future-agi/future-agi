import { describe, expect, it } from "vitest";
import {
  headerShipTone,
  headerStatusText,
  nothingRanYet,
} from "../headerVerdict";
import { runProgressOf } from "src/sections/common/Runs/runStatus";
import { PLAIN, POLITE, RUNS, matrixOf } from "./unscoredRuns.fixture";

describe("the header's tone while a row waits for a score", () => {
  const toneOf = (status) =>
    headerShipTone({
      // #11 fails rows 1, 2 and 4; row 3 ran and has no score.
      matrix: matrixOf({
        [POLITE]: [
          [1, 0],
          [1, 0],
          [null, null],
          [1, 0],
        ],
      }),
      runIds: [PLAIN, POLITE],
      baselineId: PLAIN,
      cand: POLITE,
      runs: RUNS.map((r) => (r.run_id === POLITE ? { ...r, status } : r)),
      noun: "row",
    });
  it("is the Matrix's Don't ship once the run has ended", () => {
    expect(toneOf("completed")).toBe("worse");
  });
  it("is none while the run can still play", () => {
    expect(toneOf("running")).toBeNull();
  });
});

describe("IT-R5 G6 P1 header status (rule 36, S3)", () => {
  const running = { key: "Running", label: "Running", active: true };
  const queued = { key: "Queued", label: "Queued", active: true };
  it("reads the runs' own progress and never says Queued once a row is done", () => {
    expect(headerStatusText(queued, { done: 23, total: 312 })).toBe(
      "Running · 23/312",
    );
    expect(headerStatusText(running, { done: 0, total: 312 })).toBe("Waiting");
    expect(headerStatusText({ key: "Completed", label: "Completed" }, {})).toBe(
      "Completed",
    );
    expect(
      headerStatusText(
        {
          key: "WaitingForResults",
          label: "Waiting for results",
          waiting: true,
        },
        { done: 0, total: 30 },
      ),
    ).toBe("Waiting");
  });
  it("nothing ran yet only when no run has a result", () => {
    expect(
      nothingRanYet([{ progress: { done: 0, total: 30 } }], runProgressOf),
    ).toBe(true);
    expect(
      nothingRanYet(
        [
          { progress: { done: 0, total: 30 } },
          { progress: { done: 3, total: 30 } },
        ],
        runProgressOf,
      ),
    ).toBe(false);
    expect(nothingRanYet([], runProgressOf)).toBe(false);
  });
});
