// A row that ran is never "not run". Two uploaded runs with no evaluation that
// gives a Pass/fail result have no success rate on any row, yet every row ran:
// no sentence built from their compare says a row was not run, that a row did
// or did not get worse, or that one run passes about as many as the other.
import { describe, expect, it } from "vitest";
import {
  SUCCESS_NEEDS_PASS_FAIL,
  compareRuns,
  notRunBy,
  notRunText,
  unscoredText,
} from "../runNumbers";
import {
  answerLines,
  shipLine,
} from "src/sections/develop-detail/ExperimentTab/leaderboardHeadline";
import { pageShipLine } from "src/sections/experiment-detail/matrix/pageShip";
import {
  coverageText,
  verdictOfCompare,
} from "src/sections/experiment-detail/matrix/verdictScope";

// A one-try cell as the server's matrix gives it.
const cell = (trial, status = "completed") => ({
  trials: [trial],
  trace_summary: [{ status, trial_number: 1, carried: false }],
  passed_evals: [[]],
  failed_evals: [[]],
});
const matrixOf = (pairs, evals = [0, 0]) => ({
  columns: {
    b: { label: "#6", pass_fail_evals: evals[0] },
    c: { label: "#5", pass_fail_evals: evals[1] },
  },
  rows: pairs.map(([b, c], i) => ({
    row_id: `r${i + 1}`,
    n: i + 1,
    cells: { ...(b ? { b } : {}), ...(c ? { c } : {}) },
  })),
});
const pair = (matrix) =>
  compareRuns({
    matrix,
    baselineId: "b",
    candidateId: "c",
    noun: "row",
    candidateEnded: true,
  });
const answer = (compare, extra = {}) =>
  answerLines({
    compare,
    verdict: verdictOfCompare(compare, { noun: "row" }),
    cand: { label: "#5", name: "A" },
    base: { label: "#6", name: "B", role: "baseline" },
    noun: "row",
    ...extra,
  });
const textOf = (a) => a.parts.map((p) => p.text).join("");
const names = { cand: "#5 A", base: "#6 B", rowLabel: (n) => `Row ${n}` };

describe("two completed runs with no Pass/fail evaluation", () => {
  const compare = pair(matrixOf(Array(3).fill([cell(null), cell(null)])));

  it("ran every row", () => {
    expect(notRunBy(compare, "candidate")).toEqual([]);
    expect(notRunBy(compare, "baseline")).toEqual([]);
    expect(notRunText(compare)).toBeNull();
    expect(coverageText(compare, { noun: "row" })).toBeNull();
    expect(compare.scopeText).toBe(
      "across 0 rows with a Pass/fail result in both runs",
    );
  });

  it("gets no verdict, only why there is none", () => {
    const a = answer(compare);
    expect(textOf(a)).toBe(SUCCESS_NEEDS_PASS_FAIL);
    expect(a.tone).toBe("tie");
    expect(a.confidence).toBeNull();
  });

  it("gets no ship advice", () => {
    const line = pageShipLine(compare, { ...names, noun: "row" });
    expect(line.text).toBe("No row has a Pass/fail result in both runs.");
    expect(line.tone).toBe("tie");
  });
});

describe("one run with no Pass/fail evaluation, the other not scored yet", () => {
  describe.each([
    ["baseline", [0, 1]],
    ["candidate", [1, 0]],
  ])("the %s has none", (_, evals) => {
    const compare = pair(
      matrixOf(Array(3).fill([cell(null), cell(null)]), evals),
    );

    it("has rows that wait for a score", () => {
      expect(compare.noPassFail).toBe(true);
      expect(unscoredText(compare)).toMatch(/^Not fully scored yet: 3 of 3/);
    });

    it("says what Success needs, not that waiting will help", () => {
      const a = answer(compare);
      expect(textOf(a)).toBe(SUCCESS_NEEDS_PASS_FAIL);
      expect(a.tone).toBe("tie");
      expect(a.confidence).toBeNull();
    });

    it("gets no ship advice", () => {
      [shipLine, pageShipLine].forEach((lineOf) => {
        const line = lineOf(compare, { ...names, noun: "row" });
        expect(line.text).toBe("No row has a Pass/fail result in both runs.");
        expect(line.tone).toBe("tie");
      });
    });
  });

  it("never says no row got worse when the other run played no row", () => {
    const compare = pair(
      matrixOf(
        [[cell(null, "not_reached"), cell(null, "not_reached")]],
        [0, 1],
      ),
    );
    const line = shipLine(compare, { ...names, noun: "row", partial: true });
    expect(line.text).toBe("No row has a Pass/fail result in both runs.");
  });
});

describe("which rows ran", () => {
  it("counts an error, an infrastructure failure and a finished try", () => {
    const compare = pair(
      matrixOf(
        [
          [cell(true), cell("error", "error")],
          [cell(true), cell("infra", "infra")],
          [cell(true), cell(null)],
        ],
        [1, 0],
      ),
    );
    expect(notRunBy(compare, "candidate")).toEqual([]);
  });

  it.each(["queued", "running", "stopped", "not_reached"])(
    "does not count a %s try",
    (status) => {
      const compare = pair(
        matrixOf([
          [cell(null), cell(null, status)],
          [cell(null), cell(null)],
        ]),
      );
      expect(notRunBy(compare, "candidate")).toEqual([1]);
      expect(notRunBy(compare, "baseline")).toEqual([]);
    },
  );

  it("does not count a row with no cell, and still says so", () => {
    const compare = pair(
      matrixOf(
        [
          [cell(true), cell(true)],
          [cell(true), null],
        ],
        [1, 1],
      ),
    );
    expect(notRunBy(compare, "candidate")).toEqual([2]);
    expect(compare.scopeText).toBe("across 1 row both ran");
    expect(notRunText(compare, { candidate: "A" })).toBe("A did not run Row 2");
  });
});

describe("a pair with no rate for another reason", () => {
  it("says no row has a result in both runs, and which rows did not run", () => {
    const compare = pair(
      matrixOf([[cell(true), cell(null, "not_reached")]], [1, 1]),
    );
    const text = textOf(
      answer(compare, {
        notRun: notRunText(compare, { candidate: "A" }),
        partialRun: { ran: "0 of 1 row", missing: "Row 1", missingCount: 1 },
      }),
    );
    expect(text).toBe(
      "#5 A and #6 B can't be compared: no row has a Pass/fail result in both runs (A did not run Row 1).",
    );
    expect(text).not.toMatch(/passes|—/);
  });

  it("the ship line covers only the rows with a result in both runs", () => {
    const compare = pair(
      matrixOf(
        [
          [cell(true), cell(true)],
          [cell(true), cell("infra", "infra")],
        ],
        [1, 1],
      ),
    );
    const line = shipLine(compare, { ...names, noun: "row" });
    expect(line.text).toBe(
      "No row got worse on the 1 with a Pass/fail result in both runs.",
    );
    expect(line.tone).toBe("tie");
  });
});
