// The results filter takes or(...) and not(...): the syntax help names them,
// and the typed text is checked against the server's limits counting only the
// comparisons (and/or/not are not conditions).
import { describe, expect, it } from "vitest";
import {
  combineFilterExpressions,
  filterSizeRefusal,
  FILTER_MAX_CONDITIONS,
} from "src/api/develop/run-results";
import { filterSyntaxText } from "../ResultsFilterBar";

const leaf = 'eq(status, "completed")';

describe("or and not in the results filter", () => {
  it("names or(...) and not(...) in the syntax help", () => {
    const syntax = filterSyntaxText([]);
    expect(syntax).toContain("or(...)");
    expect(syntax).toContain("not(...)");
    expect(syntax).toMatch(/or\(eq\(status, "error"\), not\(/);
  });

  it("counts only comparisons against the condition cap", () => {
    const fits = `or(${Array(FILTER_MAX_CONDITIONS).fill(leaf).join(",")})`;
    expect(filterSizeRefusal(fits)).toBe("");
    const over = `or(${Array(FILTER_MAX_CONDITIONS + 1).fill(leaf).join(",")})`;
    expect(filterSizeRefusal(over)).toContain("at most");
    expect(filterSizeRefusal(`not(${leaf})`)).toBe("");
  });

  it("ANDs a typed or(...) with the movement chips as one call", () => {
    const movement = 'eq(vs_baseline.m-1, "worse")';
    expect(combineFilterExpressions(`or(${leaf}, not(${leaf}))`, movement)).toBe(
      `and(or(${leaf}, not(${leaf})), ${movement})`,
    );
  });
});
