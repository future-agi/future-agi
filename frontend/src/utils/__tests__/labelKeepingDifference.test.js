import { describe, it, expect } from "vitest";
import { labelKeepingDifference } from "../labelKeepingDifference";

const ROOT = "walk4-root-agent-run-mx057otr";
const ANSWER = "walk4-child-llm-answer-mx057otr";
const REVIEW = "walk4-child-llm-review-mx057otr";
const LONG_A = `walk4-${"a".repeat(44)}-mx057otr1`;
const LONG_B = `walk4-${"b".repeat(44)}-mx057otr1`;

const codePoints = (value) => Array.from(value).length;

describe("labelKeepingDifference", () => {
  it.each([
    [
      "seed sibling, graph 1440 (answer)",
      ANSWER,
      [REVIEW],
      17,
      "…answer-mx057otr",
    ],
    [
      "seed sibling, graph 1440 (review)",
      REVIEW,
      [ANSWER],
      17,
      "…review-mx057otr",
    ],
    ["seed sibling, graph 390 (answer)", ANSWER, [REVIEW], 13, "…answer…57otr"],
    ["seed sibling, graph 390 (review)", REVIEW, [ANSWER], 13, "…review…57otr"],
    [
      "seed page rows, NameCell 390",
      ANSWER,
      [ROOT, ANSWER, REVIEW],
      32,
      ANSWER,
    ],
    [
      "seed page rows, tighter budget",
      ANSWER,
      [ROOT, ANSWER, REVIEW],
      20,
      "…answer-mx057otr",
    ],
    [
      "seed root vs page rows",
      ROOT,
      [ROOT, ANSWER, REVIEW],
      20,
      "…root-agen…-mx057otr",
    ],
    ["empty peers", ROOT, [], 17, "walk4-ro…mx057otr"],
    [
      "self, duplicates, empty only",
      ANSWER,
      [ANSWER, ANSWER, ""],
      17,
      "walk4-ch…mx057otr",
    ],
    ["short name", "ChatOpenAI", ["ChatOpenAI", "x"], 17, "ChatOpenAI"],
    [
      "name is a prefix of a peer",
      "agent-step-planner-call",
      ["agent-step-planner-call-retry"],
      17,
      "…call",
    ],
    [
      "differing segment longer than maxChars",
      "walk4-supercalifragilisticexpialidocious-x",
      ["walk4-superman-x"],
      17,
      "…supercal…cious-x",
    ],
    [
      "difference deep inside one segment",
      "walk4-abcdefghijklmnopXYZ-tail",
      ["walk4-abcdefghijklmnopQRS-tail"],
      17,
      "…XYZ-tail",
    ],
    [
      "60-character name differing at char 6",
      LONG_A,
      [LONG_B],
      17,
      "…aaaaaaaa…057otr1",
    ],
  ])("%s", (_case, name, peers, maxChars, expected) => {
    const label = labelKeepingDifference(name, peers, maxChars);
    expect(label).toBe(expected);
    expect(codePoints(label)).toBeLessThanOrEqual(maxChars);
  });

  it("rejects a maxChars that is not an integer of at least 5", () => {
    expect(() => labelKeepingDifference(ANSWER, [REVIEW], 4)).toThrow(
      RangeError,
    );
    expect(() => labelKeepingDifference(ANSWER, [REVIEW], 12.5)).toThrow(
      RangeError,
    );
    expect(() => labelKeepingDifference(ANSWER, [REVIEW], "17")).toThrow(
      RangeError,
    );
  });

  it("ignores non-string peers and keeps the first differing character", () => {
    const label = labelKeepingDifference(
      ANSWER,
      [null, 7, undefined, REVIEW],
      9,
    );
    expect(codePoints(label)).toBeLessThanOrEqual(9);
    expect(label).toContain("a");
    expect(label.startsWith("…a")).toBe(true);
  });

  it("counts lengths in code points", () => {
    const name = "agent-😀😀😀😀😀😀-x";
    const label = labelKeepingDifference(name, ["agent-other-x"], 8);
    expect(codePoints(label)).toBeLessThanOrEqual(8);
    expect(label.startsWith("…😀")).toBe(true);
  });

  it("handles a very large peer list without exhausting the stack", () => {
    const peers = Array.from({ length: 250000 }, (_, i) => `prefix-peer-${i}`);
    expect(labelKeepingDifference("prefix-name-tail", peers, 5)).toBe("…na…l");
  });
});
