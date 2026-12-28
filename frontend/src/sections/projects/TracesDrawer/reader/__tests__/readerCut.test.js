import { describe, expect, it } from "vitest";
import { cutsOf, USUAL } from "../readerCut";

const LINE = 22;

// A message as it is drawn: every line of it is one line high.
const message = (lines) => {
  const text = lines.join("\n");
  const lineAt = (k) => text.slice(0, k).split("\n").length;
  return { text, tall: lines.length * LINE, bottom: (k) => lineAt(k) * LINE };
};
const numbered = (n) => Array.from({ length: n }, (_, k) => `Line ${k + 1}`);
// What stays of it, and how many lines each fold says it hides.
const drawn = (lines, options) => {
  const { text, tall, bottom } = message(lines);
  const cuts = cutsOf({ text, tall, bottom, ...options });
  let at = 0;
  const parts = [];
  cuts.forEach(({ from, to, lines: n }) => {
    parts.push(...text.slice(at, from).trim().split("\n"), n);
    at = to;
  });
  const rest = text.slice(at).trim();
  return [...parts, ...(rest ? rest.split("\n") : [])];
};

describe("the part of a long message that stays", () => {
  const five = { rows: 5, slack: 0 };

  it("is its first lines, for they say what it is, and its last, for they ask", () => {
    expect(drawn(numbered(20), five)).toEqual([
      ...["Line 1", "Line 2", 16],
      ...["Line 19", "Line 20"],
    ]);
    expect(drawn(numbered(20), { rows: 8, slack: 0 })).toEqual([
      ...["Line 1", "Line 2", "Line 3", 13],
      ...["Line 17", "Line 18", "Line 19", "Line 20"],
    ]);
  });

  it("is the quoted words in the place of its last lines", () => {
    const quote = 9 * LINE;
    expect(drawn(numbered(20), { ...five, quote })).toEqual([
      ...["Line 1", "Line 2", 7],
      ...["Line 10", "Line 11", 9],
    ]);
    // Words that stand in its first lines are there already.
    expect(drawn(numbered(20), { ...five, quote: 0 })).toEqual(
      drawn(numbered(20), five),
    );
    // At its end nothing more is folded after them.
    expect(drawn(numbered(20), { ...five, quote: 18 * LINE }).at(-1)).toBe(
      "Line 20",
    );
  });

  it("is all of it where a fold would hide half a dozen lines", () => {
    const high = Math.floor((USUAL.rows * LINE + USUAL.slack) / LINE);
    expect(drawn(numbered(high), USUAL)).toEqual(numbered(high));
    expect(drawn(numbered(high + 1), USUAL)).toHaveLength(8);
  });

  it("does not count empty lines", () => {
    const lines = numbered(20);
    const spaced = lines.flatMap((one, k) => (k === 9 ? [one, "", ""] : [one]));
    expect(drawn(spaced, five)[2]).toBe(16);
  });
});
