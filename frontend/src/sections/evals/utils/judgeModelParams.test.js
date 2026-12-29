import { describe, it, expect } from "vitest";
import {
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

describe("pickJudgeModelParams", () => {
  it("keeps honored numeric keys, including zero", () => {
    expect(
      pickJudgeModelParams({ temperature: 0, max_tokens: 256, top_p: 0.5 }),
    ).toEqual({ temperature: 0, max_tokens: 256 });
  });

  it("drops non-numeric values and returns null when empty", () => {
    expect(pickJudgeModelParams({ temperature: "0.2" })).toBeNull();
    expect(pickJudgeModelParams({ temperature: null })).toBeNull();
    expect(pickJudgeModelParams({})).toBeNull();
    expect(pickJudgeModelParams(null)).toBeNull();
  });
});
