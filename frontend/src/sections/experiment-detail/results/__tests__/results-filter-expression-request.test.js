// The filter bar's expression goes to the results read as the strict
// `filter=` expression, lives in the URL as `filter=`, and is ANDed with the
// per-evaluator movement filter when both apply. A 400 the read gives for the
// expression reads as the parser's message and position.
import { describe, expect, it } from "vitest";
import {
  combineFilterExpressions,
  resultsFilterError,
  runResultsParams,
} from "src/api/develop/run-results";
import {
  patchSearch,
  readResultsState,
} from "src/sections/experiment-detail/results/useResultsUrlState";
import { resultsViewOf } from "src/sections/common/export/resultsExport";

const base = { runIds: ["run-a", "run-b"], baselineId: "run-a" };
const typed = 'eq(status, "error")';
const movement = {
  type: "movement",
  metric: "m-1",
  dir: "regressed",
  run: "run-b",
};
const movementText = 'and(eq(run_id, "run-b"), eq(vs_baseline.m-1, "worse"))';

// The app's axios rejects with the response body plus `statusCode`.
const refusal = (message, { status = 400, field = "filter" } = {}) => ({
  status: false,
  type: "validation_error",
  code: "invalid",
  detail: `${field}: ${message}`,
  message: `${field}: ${message}`,
  attr: field,
  details: { [field]: [message] },
  statusCode: status,
});

describe("the typed expression in the results read", () => {
  it("is sent as filter=", () => {
    const params = runResultsParams({ ...base, pills: [], filter: typed });
    expect(params.filter).toBe(typed);
    expect(params.filters).toBeUndefined();
  });

  it("is left out when empty or blank", () => {
    expect(runResultsParams({ ...base, filter: "" }).filter).toBeUndefined();
    expect(runResultsParams({ ...base, filter: "   " }).filter).toBeUndefined();
    expect(runResultsParams({ ...base }).filter).toBeUndefined();
  });

  it("is ANDed with the movement filter, typed expression first", () => {
    const params = runResultsParams({
      ...base,
      pills: [movement],
      filter: typed,
    });
    expect(params.filter).toBe(`and(${typed}, ${movementText})`);
  });

  it("leaves the movement filter alone without a typed expression", () => {
    expect(runResultsParams({ ...base, pills: [movement] }).filter).toBe(
      movementText,
    );
  });

  it("combines only the parts that are set", () => {
    expect(combineFilterExpressions("", "")).toBe("");
    expect(combineFilterExpressions(typed, "")).toBe(typed);
    expect(combineFilterExpressions("", movementText)).toBe(movementText);
    expect(combineFilterExpressions(` ${typed} `, movementText)).toBe(
      `and(${typed}, ${movementText})`,
    );
  });
});

describe("a typed expression that is not one call", () => {
  const list = 'eq(status, "error"), lt(eval.abc, 0.5)';

  it("is sent unchanged with a movement chip, as without one", () => {
    const without = runResultsParams({ ...base, pills: [], filter: list });
    const withChip = runResultsParams({
      ...base,
      pills: [movement],
      filter: list,
    });
    expect(without.filter).toBe(list);
    expect(withChip.filter).toBe(list);
  });

  it("is sent unchanged when it is one call followed by more text", () => {
    expect(combineFilterExpressions("eq(a, 1) eq(b, 2)", movementText)).toBe(
      "eq(a, 1) eq(b, 2)",
    );
    expect(combineFilterExpressions("eq(a, 1", movementText)).toBe("eq(a, 1");
    expect(combineFilterExpressions("status", movementText)).toBe("status");
  });

  it("still combines one call whose strings hold commas and brackets", () => {
    const call = 'eq(status, "a), eq(b")';
    expect(combineFilterExpressions(call, movementText)).toBe(
      `and(${call}, ${movementText})`,
    );
    expect(
      combineFilterExpressions("and(eq(a, 1), eq(b, 2))", movementText),
    ).toBe(`and(and(eq(a, 1), eq(b, 2)), ${movementText})`);
  });
});

describe("the expression in the URL", () => {
  it("reads filter= from the link", () => {
    const state = readResultsState(
      new URLSearchParams(`filter=${encodeURIComponent(typed)}`),
    );
    expect(state.filter).toBe(typed);
  });

  it("reads no expression as empty", () => {
    expect(readResultsState(new URLSearchParams("")).filter).toBe("");
  });

  it("is written and removed with the other keys", () => {
    const set = patchSearch("?show=worse", { filter: typed });
    expect(set.get("filter")).toBe(typed);
    expect(set.get("show")).toBe("worse");
    expect(patchSearch(set.toString(), { filter: null }).has("filter")).toBe(
      false,
    );
  });

  it("reaches the export view read from the URL", () => {
    const view = resultsViewOf({
      search: `?filter=${encodeURIComponent(typed)}`,
      runIds: ["run-a", "run-b"],
      baselineId: "run-a",
    });
    expect(view.filter).toBe(typed);
    expect(runResultsParams(view).filter).toBe(typed);
  });
});

describe("a refused expression", () => {
  it("reads the parser's message and position", () => {
    const error = refusal(
      "Expected ')' at position 18, found end of expression.",
    );
    expect(resultsFilterError(error)).toEqual({
      message: "Expected ')' at position 18, found end of expression.",
      position: 18,
    });
  });

  it("reads a message without a position", () => {
    expect(
      resultsFilterError(
        refusal("Unknown field 'nonsense'. Supported fields: run_id."),
      ),
    ).toEqual({
      message: "Unknown field 'nonsense'. Supported fields: run_id.",
      position: null,
    });
  });

  it("counts the position in the typed text when the movement filter was ANDed in", () => {
    const error = refusal("Expected ')' at position 22, found ','.");
    expect(resultsFilterError(error, { combined: true })).toEqual({
      message: "Expected ')' at position 18, found ','.",
      position: 18,
    });
  });

  it("reads a plain axios error too", () => {
    const error = {
      response: { status: 400, data: refusal("Expected ')' at position 3.") },
    };
    expect(resultsFilterError(error)).toEqual({
      message: "Expected ')' at position 3.",
      position: 3,
    });
  });

  it("falls back to the envelope message", () => {
    const error = {
      statusCode: 400,
      attr: "filter",
      message: "filter: or(...) is not supported.",
    };
    expect(resultsFilterError(error)).toEqual({
      message: "or(...) is not supported.",
      position: null,
    });
  });

  it("is not a refused expression for other errors", () => {
    expect(
      resultsFilterError(refusal("Select 1-8 runs.", { field: "runs" })),
    ).toBeNull();
    expect(resultsFilterError(refusal("boom", { status: 500 }))).toBeNull();
    expect(resultsFilterError(new Error("Network Error"))).toBeNull();
    expect(resultsFilterError(null)).toBeNull();
  });
});
