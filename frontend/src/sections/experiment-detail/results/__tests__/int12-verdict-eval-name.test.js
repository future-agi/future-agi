import { describe, expect, it } from "vitest";
import { namedWorse } from "../ResultsVerdict";

describe("int12 verdict names the evaluator in words", () => {
  it("answer_correctness reads Answer correctness", () => {
    const v = namedWorse(
      { parts: [{ t: "term", k: "worse", text: "worse 9" }] },
      "answer_correctness",
    );
    expect(v.parts[0].text).toBe("worse on Answer correctness 9");
  });
});
