import { describe, it, expect } from "vitest";
import {
  JUDGE_MODEL_PARAM_KEYS,
  judgeModelSupportsParams,
  pickJudgeModelParams,
} from "./judgeModelParams";

describe("judgeModelSupportsParams", () => {
  it("offers params for provider models", () => {
    expect(judgeModelSupportsParams("gpt-4o-mini")).toBe(true);
    expect(judgeModelSupportsParams("claude-sonnet-4-5")).toBe(true);
  });

  it("hides params for built-in, decision and missing models", () => {
    expect(judgeModelSupportsParams("turing_large")).toBe(false);
    expect(judgeModelSupportsParams("turing_flash")).toBe(false);
    expect(judgeModelSupportsParams("jev-latest")).toBe(false);
    expect(judgeModelSupportsParams("decision/openrouter/x")).toBe(false);
    expect(judgeModelSupportsParams("")).toBe(false);
    expect(judgeModelSupportsParams(undefined)).toBe(false);
  });
});

describe("pickJudgeModelParams (#18566)", () => {
  it("includes reasoning_effort in JUDGE_MODEL_PARAM_KEYS", () => {
    expect(JUDGE_MODEL_PARAM_KEYS).toEqual([
      "temperature",
      "max_tokens",
      "reasoning_effort",
    ]);
  });

  it("keeps honored numeric keys (including zero) and valid reasoning_effort", () => {
    expect(
      pickJudgeModelParams({
        temperature: 0,
        max_tokens: 256,
        top_p: 0.5,
        reasoning_effort: "high",
      }),
    ).toEqual({ temperature: 0, max_tokens: 256, reasoning_effort: "high" });
  });

  it("drops invalid/auto reasoning_effort and non-numeric values, returning null when empty", () => {
    expect(pickJudgeModelParams({ temperature: "0.2" })).toBeNull();
    expect(pickJudgeModelParams({ temperature: null })).toBeNull();
    expect(pickJudgeModelParams({ reasoning_effort: "auto" })).toBeNull();
    expect(pickJudgeModelParams({ reasoning_effort: "bogus" })).toBeNull();
    expect(pickJudgeModelParams({})).toBeNull();
    expect(pickJudgeModelParams(null)).toBeNull();
  });
});
