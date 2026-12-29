import { describe, expect, it } from "vitest";
import { quoteOf } from "../readingWords";
import {
  counted,
  isQuiet,
  placed,
  pressed,
  RIGHT,
  withMine,
  WRONG,
} from "../verdictModel";
import { everyWord, rowWords, stateWords, tally } from "../verdictWords";
import { found } from "./conversations";

const by = (name, word, extra = {}) => ({
  ...word,
  by: name && { id: name, name },
  mine: false,
  at: "2026-12-26T14:02:00Z",
  ...extra,
});
const mine = (word) => by("Me", word, { mine: true });
const nothing = { ...WRONG, nothing_broke: true };
const inTurn = (turn) => ({ ...WRONG, turn });

describe("what one press says", () => {
  it("is Right or Wrong, and the same again takes it back", () => {
    expect(pressed(null, RIGHT)).toBe(RIGHT);
    expect(pressed(mine(WRONG), RIGHT)).toBe(RIGHT);
    expect(pressed(mine(RIGHT), RIGHT)).toBeNull();
    // Also when it said where: the whole answer goes.
    expect(pressed(mine(nothing), WRONG)).toBeNull();
  });

  it("names the place after Wrong, and the same again leaves it at that", () => {
    expect(placed(mine(WRONG), { nothing_broke: true })).toEqual(nothing);
    expect(placed(mine(nothing), { nothing_broke: true })).toEqual(WRONG);
    expect(placed(mine(nothing), { turn: 3 })).toEqual(inTurn(3));
    expect(placed(mine(inTurn(3)), { turn: 3 })).toEqual(WRONG);
    expect(placed(mine(inTurn(3)), { turn: 4 })).toEqual(inTurn(4));
  });

  it("stands first at once, in the place of what one said before", () => {
    const others = [by("Asha", RIGHT)];
    const list = withMine([mine(RIGHT), ...others], WRONG, "now");
    expect(list.map((one) => [one.verdict, one.mine])).toEqual([
      ["wrong", true],
      ["right", false],
    ]);
    expect(withMine(list, null, "now")).toEqual(others);
  });

  it("is counted once a conversation, by the newest word", () => {
    const nine = { total: 9, right: 8 };
    expect(counted(nine, null, RIGHT)).toEqual({ total: 10, right: 9 });
    expect(counted(nine, RIGHT, WRONG)).toEqual({ total: 9, right: 7 });
    expect(counted(nine, RIGHT, null)).toEqual({ total: 8, right: 7 });
    expect(counted(undefined, null, RIGHT)).toBeUndefined();
  });
});

describe("the red of a reading", () => {
  it("is quiet once the newest word is wrong, unless it means the same place", () => {
    expect(isQuiet(null, 2)).toBe(false);
    expect(isQuiet(RIGHT, 2)).toBe(false);
    expect(isQuiet(WRONG, 2)).toBe(true);
    expect(isQuiet(nothing, 2)).toBe(true);
    expect(isQuiet(inTurn(3), 2)).toBe(true);
    expect(isQuiet(inTurn(2), 2)).toBe(false);
  });

  it("leaves the quote of a row or a card too", () => {
    const quotes = [{ text: "It is done", turn: 1, broke: true }];
    const row = (verdict) => quoteOf(found({ quotes, verdict }));
    expect(row(null).broke).toBe(true);
    expect(row(RIGHT).broke).toBe(true);
    expect(row(WRONG)).toEqual({ ...quotes[0], broke: false });
    expect(row(inTurn(1)).broke).toBe(true);
  });

  // "function generateImage(text) {" stood for a conversation the agent had
  // refused in words.
  it("says words before a line of code, and the code where there is no more", () => {
    const code = { text: "function draw(text) {", turn: 2, broke: true };
    const words = { text: "That is beyond the scope", turn: 1, broke: false };
    expect(quoteOf(found({ quotes: [code, words] }))).toEqual(words);
    expect(quoteOf(found({ quotes: [code] }))).toEqual(code);
    // Words with a bracket, a sign or a name left unfilled are words.
    for (const text of ["Hello {name}, it is done", "Paid (twice); sorry"]) {
      const said = { text, turn: 2, broke: true };
      expect(quoteOf(found({ quotes: [said, words] }))).toEqual(said);
    }
  });
});

describe("the words", () => {
  it.each([
    [null, "AI reading, not reviewed."],
    [mine(RIGHT), "AI reading, found right by you."],
    [mine(nothing), "Found wrong by you: nothing broke."],
    [mine(inTurn(6)), "Found wrong by you: broke in turn 9."],
    [mine(inTurn(2)), "Found wrong by you: another reason."],
    [by("Asha", RIGHT), "Asha: right."],
    [mine(WRONG), "Found wrong by you."],
    [by("Asha", nothing), "Asha: wrong, nothing broke."],
    // Turn 6 of the reading is turn 9 on the screen, and 7 is not loaded.
    [by("Asha", inTurn(6)), "Asha: wrong, broke in turn 9."],
    [by("Asha", inTurn(7)), "Asha: wrong, broke in another turn."],
    [by("Asha", inTurn(2)), "Asha: wrong, another reason."],
    [by("", WRONG), "A former member: wrong."],
    [by("Asha", WRONG, { by: { id: "a", name: "" } }), "A teammate: wrong."],
  ])("say who says what: %#", (word, expected) => {
    const numberOf = (turn) => ({ 6: 9 })[turn] ?? null;
    expect(stateWords(word, 2, numberOf)).toBe(expected);
  });

  it("list every person's word with its moment", () => {
    const lines = everyWord([by("Asha", nothing), mine(RIGHT)], 2);
    // In the browser's own language: "Dec 26, 2:02 PM" or "26 Dec, 14:02".
    expect(lines).toEqual([
      expect.stringMatching(
        /^Asha: wrong, nothing broke, (26 Dec|Dec 26), \d{1,2}:\d\d(\s[AP]M)?$/,
      ),
      expect.stringMatching(
        /^You: right, (26 Dec|Dec 26), \d{1,2}:\d\d(\s[AP]M)?$/,
      ),
    ]);
  });

  it.each([
    [null, ""],
    [RIGHT, "Found right"],
    [WRONG, "Found wrong"],
    [nothing, "Nothing broke"],
    // A row does not know what the screen calls that turn.
    [inTurn(6), "Broke in another turn"],
    [inTurn(2), "Found wrong"],
  ])("stand short in a row: %#", (word, expected) => {
    expect(rowWords(word, 2)).toBe(expected);
  });

  it("count the checked ones at the head of a list", () => {
    expect(tally({ total: 9, right: 8 }, 108)).toBe(
      "9 of 108 checked, 8 right, 1 wrong",
    );
    expect(tally({ total: 1200, right: 1200 }, 8119)).toBe(
      "1,200 of 8,119 checked, 1,200 right",
    );
    expect(tally({ total: 9, right: 7 }, 58)).toBe(
      "9 of 58 checked, 7 right, 2 wrong",
    );
    expect(tally({ total: 0, right: 0 }, 108)).toBe("");
    expect(tally(null, 108)).toBe("");
  });
});
