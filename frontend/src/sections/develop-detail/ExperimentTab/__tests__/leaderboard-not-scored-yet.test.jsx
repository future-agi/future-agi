// The Leaderboard answer of a run that has ended while some of its rows have
// no score (the plan's evaluations a minute were used up): it is not "still
// running", its rows were run, and the ship line counts the rows that wait
// for a score. With no row scored in both runs, neither run passes more.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, screen } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import axios from "src/utils/axios";
import {
  SUCCESS_NEEDS_PASS_FAIL,
  runRate,
} from "src/sections/common/Runs/runNumbers";
import {
  LOUD_OLD,
  PLAIN,
  PLAIN_OLD,
  POLITE,
  RUNS,
  matrixOf,
} from "src/sections/experiment-detail/matrix/__tests__/unscoredRuns.fixture";
import LeaderboardAnswer from "../LeaderboardAnswer";

vi.mock("src/components/iconify", () => ({ default: () => null }));

let getSpy = null;
beforeEach(() => {
  getSpy = vi
    .spyOn(axios, "get")
    .mockImplementation(() => new Promise(() => {}));
});
afterEach(() => {
  cleanup();
  getSpy.mockRestore();
});

const answerOf = (matrix, candId, { baseId = PLAIN, status, extra } = {}) => {
  const runs = RUNS.filter((r) => [candId, baseId].includes(r.run_id)).map(
    (r) => ({
      ...r,
      ...extra,
      ...(status && r.run_id === candId ? { status } : {}),
    }),
  );
  const byRun = Object.fromEntries(
    runs.map((r) => [r.run_id, { rate: runRate({ matrix, runId: r.run_id }) }]),
  );
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <LeaderboardAnswer
        runs={runs}
        allRuns={runs}
        numbers={{ byRun, matrix, noun: "row" }}
        baselineRun={runs.find((r) => r.run_id === baseId)}
        datasetId="ds-1"
        datasetKind="default"
      />
    </QueryClientProvider>,
  );
  return screen.getByTestId("leaderboard-answer").textContent;
};
const shipText = () => screen.getByTestId("leaderboard-ship").textContent;

describe("the Leaderboard answer of an ended run with missing scores", () => {
  it("counts the rows that wait for a score, and is not still running", () => {
    const text = answerOf(matrixOf(), PLAIN_OLD);
    // Short answer scored all four rows in both runs.
    expect(text).toContain("of 4 rows (");
    expect(text).not.toMatch(/still running|not run|both ran/i);
    expect(shipText()).toBe(
      "No row got worse on the 4 with scores in both runs. Not fully scored yet: 3 of 4 rows for #5 Plain bot.",
    );
  });

  it("still names a real failure", () => {
    const matrix = matrixOf({
      [POLITE]: [
        [1, 0],
        [1, 0],
        [null, null],
        [1, 1],
      ],
    });
    answerOf(matrix, POLITE);
    expect(shipText()).toMatch(
      /^Don't ship #11 Polite bot yet: it fails Row 1 and Row 2, which #12 Plain bot passes\. Not fully scored yet: 1 of 4 rows for #11 Polite bot\./,
    );
  });

  it("counts the rows compared the same way under a drop beyond noise", () => {
    const matrix = matrixOf({
      [POLITE]: [
        [1, 0],
        [1, 0],
        [null, null],
        [1, 0],
      ],
    });
    const text = answerOf(matrix, POLITE);
    expect(text).toContain("on the 3 rows with scores in both runs");
    expect(text).not.toMatch(/both ran|did not run/);
    expect(shipText()).toMatch(
      /^Don't ship #11 yet: 3 rows got worse, which #12 Plain bot handled\. Not fully scored yet: 1 of 4 rows for #11 Polite bot\./,
    );
  });

  it("says not run only of the row that never ran", () => {
    const matrix = matrixOf();
    delete matrix.rows[3].cells[PLAIN_OLD];
    const text = answerOf(matrix, PLAIN_OLD);
    expect(text).toContain("but it ran 3 of 4 rows: Row 4 was not run");
    expect(shipText()).toMatch(/Not fully scored yet: 2 of 4 rows for #5/);
  });

  it("keeps Still running for a run that can still play", () => {
    const text = answerOf(matrixOf(), PLAIN_OLD, { status: "running" });
    expect(text).toMatch(/still running, so these numbers will move/i);
    expect(screen.queryByTestId("leaderboard-ship")).toBeNull();
  });
});

describe("a baseline with no scored row", () => {
  it("is not compared: neither run passes more, fewer or about as many", () => {
    const matrix = matrixOf({ [LOUD_OLD]: Array(4).fill([null, null]) });
    const text = answerOf(matrix, PLAIN, { baseId: LOUD_OLD });
    expect(text).toContain(
      "#12 Plain bot and #3 Loud bot can't be compared yet: no row has scores in both runs.",
    );
    expect(text).not.toMatch(/passes|within noise|0 better/);
    expect(shipText()).toBe(
      "Not fully scored yet: 4 of 4 rows for #3 Loud bot.",
    );
  });
});

describe("one run with no Pass/fail evaluation, the other not scored yet", () => {
  const none = Array(4).fill([null, null]);

  it.each([
    ["the baseline", PLAIN, POLITE],
    ["the candidate", POLITE, PLAIN],
  ])(
    "says what Success needs and gives no ship line: %s has none",
    (_, withoutId, waitingId) => {
      const matrix = matrixOf({ [withoutId]: none, [waitingId]: none });
      matrix.columns[withoutId].pass_fail_evals = 0;
      expect(matrix.columns[waitingId].pass_fail_evals).toBe(2);
      // An uploaded run's own rate counts its finished rows.
      const text = answerOf(matrix, POLITE, {
        extra: { success_rate: { passed: 4, total: 4 } },
      });
      expect(text).toContain(SUCCESS_NEEDS_PASS_FAIL);
      expect(text).not.toMatch(
        /can't be compared|got worse|Not fully scored yet|passes/,
      );
      expect(screen.queryByTestId("leaderboard-ship")).toBeNull();
    },
  );
});

describe("two finished runs with no Pass/fail evaluation", () => {
  it("say what Success needs, never a tie or rows that were not run", () => {
    const none = Array(4).fill([null, null]);
    const matrix = matrixOf({ [PLAIN]: none, [POLITE]: none });
    matrix.columns[PLAIN].pass_fail_evals = 0;
    matrix.columns[POLITE].pass_fail_evals = 0;
    // An uploaded run's own rate counts its finished rows.
    const text = answerOf(matrix, POLITE, {
      extra: { success_rate: { passed: 4, total: 4 } },
    });
    expect(text).toContain(SUCCESS_NEEDS_PASS_FAIL);
    expect(text).not.toMatch(/passes|about as many|not run|it ran|— vs —/);
    expect(screen.queryByTestId("leaderboard-ship")).toBeNull();
  });
});
