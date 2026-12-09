import { describe, expect, it } from "vitest";
import { evalVerdictLabel } from "../EvalRollupSection/evalVerdictLabel";

describe("evalVerdictLabel", () => {
  it.each([
    ["pass", "Pass"],
    ["fail", "Fail"],
    ["pAsS", "Pass"],
    ["fAiL", "Fail"],
    [true, "Pass"],
    [false, "Fail"],
  ])("labels verdict %j as %s", (value, label) => {
    expect(evalVerdictLabel(value)).toBe(label);
  });

  it.each([
    ["Needs review", "Needs review"],
    ["false", "false"],
    [" pass ", " pass "],
    [0, "0"],
    [null, "—"],
    [undefined, "—"],
    [["pass", "fail"], "pass, fail"],
  ])("keeps the existing breakdown text for %j", (value, label) => {
    expect(evalVerdictLabel(value)).toBe(label);
  });
});
