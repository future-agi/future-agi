import { describe, it, expect } from "vitest";
import { getEvalRunErrorMessage } from "src/sections/evals/evalRunError";

describe("getEvalRunErrorMessage for eval run drawers and pages", () => {
  const FALLBACK = "Failed to run evaluations";

  it("surfaces flattened backend result detail instead of the generic fallback", () => {
    const err = {
      status: 400,
      result: "Model gpt-4o-mini requires an active OpenAI key in this workspace.",
    };
    expect(getEvalRunErrorMessage(err, FALLBACK)).toBe(
      "Model gpt-4o-mini requires an active OpenAI key in this workspace.",
    );
  });

  it("surfaces nested response.data.detail or error fields", () => {
    const err = {
      response: {
        status: 422,
        data: { detail: "Dataset has no rows matching the selected filter." },
      },
    };
    expect(getEvalRunErrorMessage(err, FALLBACK)).toBe(
      "Dataset has no rows matching the selected filter.",
    );
  });

  it("falls back cleanly when no usable server detail is present", () => {
    expect(getEvalRunErrorMessage({}, FALLBACK)).toBe(FALLBACK);
  });
});
