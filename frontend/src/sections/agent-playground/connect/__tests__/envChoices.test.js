import { describe, expect, it } from "vitest";
import {
  choiceKey,
  choiceLabel,
  choiceNames,
  choiceNeededText,
  choiceOf,
  choiceSatisfied,
  choicesPayload,
  mergeChoices,
  missingChoiceText,
  normaliseChoices,
} from "../envChoices";

const PAIR = ["AGENTCC_API_KEY", "OPENAI_API_KEY"];

describe("normaliseChoices", () => {
  it("turns name lists into labelled groups", () => {
    expect(normaliseChoices([PAIR])).toEqual([
      { names: PAIR, label: "AGENTCC_API_KEY or OPENAI_API_KEY" },
    ]);
  });

  it("keeps a group's own label", () => {
    expect(
      normaliseChoices([{ names: PAIR, label: "AGENTCC_API_KEY + X" }]),
    ).toEqual([{ names: PAIR, label: "AGENTCC_API_KEY + X" }]);
  });

  it.each([
    ["no list", undefined],
    ["null", null],
    ["a string", "OPENAI_API_KEY"],
    ["empty groups", [[], [""], null]],
  ])("reads %s as no groups", (_label, raw) => {
    expect(normaliseChoices(raw)).toEqual([]);
  });

  it("drops blank and repeated names and repeated groups", () => {
    expect(
      normaliseChoices([
        [" OPENAI_API_KEY ", "", "OPENAI_API_KEY", "AGENTCC_API_KEY"],
        PAIR,
      ]),
    ).toEqual([
      {
        names: ["OPENAI_API_KEY", "AGENTCC_API_KEY"],
        label: "OPENAI_API_KEY or AGENTCC_API_KEY",
      },
    ]);
  });
});

describe("mergeChoices", () => {
  it("merges scan and preflight groups once by their sorted names", () => {
    expect(
      mergeChoices(
        [PAIR, ["A_KEY", "B_KEY"]],
        [
          { names: ["OPENAI_API_KEY", "AGENTCC_API_KEY"], label: "other" },
          { names: ["C_KEY", "D_KEY"], label: "C_KEY or D_KEY" },
        ],
      ),
    ).toEqual([
      { names: PAIR, label: "AGENTCC_API_KEY or OPENAI_API_KEY" },
      { names: ["A_KEY", "B_KEY"], label: "A_KEY or B_KEY" },
      { names: ["C_KEY", "D_KEY"], label: "C_KEY or D_KEY" },
    ]);
  });

  it("takes an absent list as none", () => {
    expect(mergeChoices(undefined, [PAIR])).toEqual([
      { names: PAIR, label: "AGENTCC_API_KEY or OPENAI_API_KEY" },
    ]);
  });
});

describe("choiceSatisfied", () => {
  it("is met once any one of its names has a value", () => {
    expect(choiceSatisfied(PAIR, { OPENAI_API_KEY: "sk-1" })).toBe(true);
    expect(choiceSatisfied({ names: PAIR }, { AGENTCC_API_KEY: "k" })).toBe(
      true,
    );
  });

  it("is unmet with no value or only blanks", () => {
    expect(choiceSatisfied(PAIR, {})).toBe(false);
    expect(choiceSatisfied(PAIR, { OPENAI_API_KEY: "   " })).toBe(false);
    expect(choiceSatisfied(PAIR, undefined)).toBe(false);
  });
});

describe("group helpers", () => {
  it("labels a group by its names", () => {
    expect(choiceLabel(PAIR)).toBe("AGENTCC_API_KEY or OPENAI_API_KEY");
    expect(missingChoiceText({ names: PAIR })).toBe(
      "One of AGENTCC_API_KEY or OPENAI_API_KEY",
    );
    expect(choiceNeededText({ names: PAIR, label: "A or B" })).toBe(
      "One of A or B is needed.",
    );
  });

  it("keys a group the same whatever the order", () => {
    expect(choiceKey(PAIR)).toBe(choiceKey([...PAIR].reverse()));
  });

  it("finds the group a name is in", () => {
    const groups = normaliseChoices([PAIR]);
    expect(choiceOf(groups, "OPENAI_API_KEY")).toBe(groups[0]);
    expect(choiceOf(groups, "LOG_LEVEL")).toBeNull();
  });

  it("sends groups as name lists and lists every name once", () => {
    const groups = [{ names: PAIR, label: "x" }, PAIR, ["B_KEY", "A_KEY"]];
    expect(choicesPayload(groups)).toEqual([PAIR, ["B_KEY", "A_KEY"]]);
    expect(choiceNames(groups)).toEqual([...PAIR, "B_KEY", "A_KEY"]);
  });
});
