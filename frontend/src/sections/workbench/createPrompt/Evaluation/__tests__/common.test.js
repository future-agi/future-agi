import { describe, it, expect } from "vitest";
import {
  CELL_STATE,
  isEvalStatusInProgress,
  isUnsavedRow,
  markEvaluationCellRunning,
  mergeUnsavedRows,
  normalizeEvaluationEntries,
  restoreEvaluationCell,
} from "../common";

const E = CELL_STATE.EMPTY;

const backendRow = (id) => ({ id, TOPIC: "backend", "Output-v2": "out" });
const localRow = (id) => ({ id, _isLocal: true, TOPIC: E, "Output-v2": E });

describe("isUnsavedRow", () => {
  it("is true for a locally-added row (flagged _isLocal)", () => {
    expect(
      isUnsavedRow({ id: "1", _isLocal: true, TOPIC: E, "Output-v2": E }),
    ).toBe(true);
  });

  it("stays true after the row is run/compared — keys off the flag, not cell contents", () => {
    expect(
      isUnsavedRow({
        id: "1",
        _isLocal: true,
        TOPIC: "unicorn",
        "Output-v2": "a story",
      }),
    ).toBe(true);
  });

  it("is false for a row with empty cells but no _isLocal flag (the old EMPTY-sniffing misfire)", () => {
    expect(isUnsavedRow({ id: "0", TOPIC: E, "Output-v2": E })).toBe(false);
  });

  it("is false for a persisted row with content", () => {
    expect(
      isUnsavedRow({ id: "0", TOPIC: "UNICORN", "Output-v2": "a story" }),
    ).toBe(false);
  });

  it("returns false for nullish input", () => {
    expect(isUnsavedRow(null)).toBe(false);
    expect(isUnsavedRow(undefined)).toBe(false);
  });
});

describe("mergeUnsavedRows", () => {
  it("Scenario 1 — added but unrun row survives an eval refetch", () => {
    // Backend has rows 0-4; user added a local row "5" and hasn't run it.
    const next = [0, 1, 2, 3, 4].map((i) => backendRow(`${i}`));
    const prev = [...next, localRow("5")];

    const merged = mergeUnsavedRows(next, prev);

    expect(merged).toHaveLength(6);
    expect(merged.at(-1)).toBe(prev.at(-1)); // same object, stable row identity
  });

  it("Scenario 2 — a run row that now persists in the backend isn't duplicated", () => {
    // Local row "5" was run; the refetch now returns it as a backend row.
    const next = [0, 1, 2, 3, 4, 5].map((i) => backendRow(`${i}`));
    const prev = [
      ...[0, 1, 2, 3, 4].map((i) => backendRow(`${i}`)),
      localRow("5"),
    ];

    const merged = mergeUnsavedRows(next, prev);

    expect(merged).toBe(next);
    expect(merged.filter((r) => r.id === "5")).toHaveLength(1);
  });

  it("Scenario 3 — no unsaved rows: returns backend rows unchanged", () => {
    const next = [0, 1, 2].map((i) => backendRow(`${i}`));
    const prev = [0, 1, 2].map((i) => backendRow(`${i}`));

    expect(mergeUnsavedRows(next, prev)).toBe(next);
  });

  it("partial persistence — first added row persists, second stays local", () => {
    // Added "5" and "6"; only "5" was run, so the backend now returns 0-5.
    const next = [0, 1, 2, 3, 4, 5].map((i) => backendRow(`${i}`));
    const prev = [
      ...[0, 1, 2, 3, 4].map((i) => backendRow(`${i}`)),
      localRow("5"),
      localRow("6"),
    ];

    const merged = mergeUnsavedRows(next, prev);

    expect(merged.map((r) => r.id)).toEqual([
      "0",
      "1",
      "2",
      "3",
      "4",
      "5",
      "6",
    ]);
    expect(merged.at(-1)._isLocal).toBe(true);
  });

  it("returns next untouched when it holds id-less placeholder rows", () => {
    // processRowData(undefined) returns 6 id-less placeholders; don't graft
    // locals onto a grid whose rows can't be keyed.
    const next = Array.from({ length: 6 }, () => ({
      Variables: "",
      Outputs: "",
    }));
    const prev = [backendRow("0"), localRow("1")];

    expect(mergeUnsavedRows(next, prev)).toBe(next);
  });

  it("returns next for non-array or empty prev", () => {
    const next = [backendRow("0")];
    expect(mergeUnsavedRows(next, [])).toBe(next);
    expect(mergeUnsavedRows(next, null)).toBe(next);
    expect(mergeUnsavedRows(null, [localRow("0")])).toBe(null);
  });

  it("keeps a sparse-id local row when the backend count grows for another reason", () => {
    // Local id "7" (from add-then-delete churn) must not be dropped just
    // because the backend grew to 6 rows — its id isn't among them.
    const next = [0, 1, 2, 3, 4, 5].map((i) => backendRow(`${i}`));
    const prev = [
      ...[0, 1, 2, 3, 4].map((i) => backendRow(`${i}`)),
      localRow("7"),
    ];

    const merged = mergeUnsavedRows(next, prev);

    expect(merged.map((r) => r.id)).toContain("7");
    expect(merged).toHaveLength(7);
  });
});

describe("isEvalStatusInProgress", () => {
  it("recognizes Running, NotStarted, and Not Started", () => {
    expect(isEvalStatusInProgress("Running")).toBe(true);
    expect(isEvalStatusInProgress("NotStarted")).toBe(true);
    expect(isEvalStatusInProgress("Not Started")).toBe(true);
    expect(isEvalStatusInProgress("Completed")).toBe(false);
    expect(isEvalStatusInProgress("Error")).toBe(false);
    expect(isEvalStatusInProgress(undefined)).toBe(false);
  });
});

describe("normalizeEvaluationEntries", () => {
  it("preserves existing Completed/Error entry statuses even when config-level eval_status is Running", () => {
    const evalOutput = {
      eval1: [
        { status: "Running", value: null, output: null },
        { status: "Completed", value: 0.9, output: "pass" },
        { status: "Error", value: null, output: null },
      ],
    };
    const evalStatus = { eval1: "Running" };

    const normalized = normalizeEvaluationEntries(evalOutput, evalStatus, 3);

    expect(normalized.eval1.map((entry) => entry.status)).toEqual([
      "Running",
      "Completed",
      "Error",
    ]);
    // Must not mutate the original cached objects.
    expect(evalOutput.eval1[1].status).toBe("Completed");
    expect(evalOutput.eval1[2].status).toBe("Error");
  });

  it("keeps idle NotStarted placeholder entries as NotStarted (not Running) when eval_output is empty", () => {
    const normalized = normalizeEvaluationEntries(
      { eval1: [] },
      { eval1: "NotStarted" },
      3,
    );

    expect(normalized.eval1).toHaveLength(3);
    expect(
      normalized.eval1.every((entry) => entry.status === "NotStarted"),
    ).toBe(true);
  });

  it("creates Running placeholder entries when eval_output is empty and eval_status is Running", () => {
    const normalized = normalizeEvaluationEntries(
      { eval1: [] },
      { eval1: "Running" },
      2,
    );

    expect(normalized.eval1).toHaveLength(2);
    expect(normalized.eval1.every((entry) => entry.status === "Running")).toBe(
      true,
    );
  });

  it("preserves completed entry statuses and fills missing ones from eval_status", () => {
    const evalOutput = {
      eval1: [{ status: "Completed", value: 1 }, { value: null }],
    };
    const normalized = normalizeEvaluationEntries(
      evalOutput,
      { eval1: "Completed" },
      2,
    );

    expect(normalized.eval1[0].status).toBe("Completed");
    expect(normalized.eval1[1].status).toBe("Completed");
  });
});

describe("markEvaluationCellRunning and restoreEvaluationCell", () => {
  it("optimistically marks only the clicked evaluation cell as Running and restores on error", () => {
    const prevCell = { status: "Completed", value: 0.85 };
    const rows = [
      { id: "0", "eval1-v1": prevCell, "eval2-v1": { status: "Completed" } },
      { id: "1", "eval1-v1": { status: "Completed", value: 0.5 } },
    ];

    const runningRows = markEvaluationCellRunning(rows, 0, "eval1", "v1");

    expect(runningRows[0]["eval1-v1"]).toEqual({
      status: "Running",
      value: 0.85,
    });
    expect(runningRows[0]["eval2-v1"]).toEqual({ status: "Completed" });
    expect(runningRows[1]).toBe(rows[1]);
    expect(rows[0]["eval1-v1"]).toBe(prevCell);

    const restoredRows = restoreEvaluationCell(
      runningRows,
      0,
      "eval1",
      "v1",
      prevCell,
    );

    expect(restoredRows[0]["eval1-v1"]).toBe(prevCell);
    expect(restoredRows[1]).toBe(rows[1]);
  });

  it("handles empty or missing cell values when marking Running", () => {
    const rows = [{ id: "0" }];
    const runningRows = markEvaluationCellRunning(rows, 0, "eval1", "v1");

    expect(runningRows[0]["eval1-v1"]).toEqual({
      value: null,
      status: "Running",
    });
  });
});
