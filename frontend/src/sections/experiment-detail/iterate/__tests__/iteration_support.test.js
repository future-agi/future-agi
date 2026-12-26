import { describe, expect, it } from "vitest";
import { changeTabsFor, unsupportedIterationReason } from "../iterateModel";

const supported = { kind: "prompt", trials: 1, quickTest: false };

describe("iteration engine support", () => {
  it.each([
    { kind: "agent" },
    { quickTest: true },
    { trials: 2 },
    { changes: [{ axis: "tools" }] },
    { then: { rest: ["another-row"] } },
    { carriedCount: 1, carryOver: true },
  ])("explains an unsupported setting before submission: %j", (settings) => {
    expect(unsupportedIterationReason({ ...supported, ...settings })).toEqual(
      expect.any(String),
    );
  });

  it("allows a prompt subset without carrying earlier results", () => {
    expect(
      unsupportedIterationReason({
        ...supported,
        carriedCount: 1,
        carryOver: false,
        changes: [{ axis: "prompt" }, { axis: "params" }],
      }),
    ).toBeNull();
  });

  it("allows all rows when there are no earlier results to carry", () => {
    expect(
      unsupportedIterationReason({
        ...supported,
        carriedCount: 0,
        carryOver: true,
      }),
    ).toBeNull();
  });

  it("offers prompt editing only for text messages and preserves the sampling default", () => {
    const run = {
      status: "Completed",
      config: {
        kind: "prompt",
        prompt: { messages: [{ role: "system", content: "Text" }] },
      },
    };
    expect(changeTabsFor(run)).toEqual(["model", "prompt"]);
    expect(
      changeTabsFor({
        ...run,
        config: {
          ...run.config,
          prompt: {
            messages: [{ role: "user", content: [{ type: "image" }] }],
          },
        },
      }),
    ).toEqual(["model"]);
  });
});
