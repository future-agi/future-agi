import { describe, expect, it } from "vitest";
import { readConversation, turnName } from "../../reader/conversationModel";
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
import {
  brokeNow,
  everyWord,
  hereWords,
  readVerdict,
  rowWords,
  stateWords,
  tally,
  UNJUDGED,
} from "../verdictWords";
import { answer, found, refund, said } from "./conversations";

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
});

describe("the words", () => {
  it.each([
    [null, "AI reading, not reviewed."],
    [mine(RIGHT), "You: right."],
    [by("Asha", RIGHT), "Asha: right."],
    [mine(WRONG), "You: wrong."],
    [by("Asha", nothing), "Asha: wrong, nothing broke."],
    [by("Asha", inTurn(6)), "Asha: wrong, broke in turn 6."],
    [by("Asha", inTurn(2)), "Asha: wrong, another reason."],
    [by("", WRONG), "A former member: wrong."],
    [by("Asha", WRONG, { by: { id: "a", name: "" } }), "A teammate: wrong."],
  ])("say who says what: %#", (word, expected) => {
    expect(stateWords(word, 2)).toBe(expected);
  });

  it("list every person's word with its moment", () => {
    const lines = everyWord([by("Asha", nothing), mine(RIGHT)], 2);
    expect(lines).toEqual([
      expect.stringMatching(/^Asha: wrong, nothing broke, 26 Dec, \d\d:\d\d$/),
      expect.stringMatching(/^You: right, 26 Dec, \d\d:\d\d$/),
    ]);
  });

  it.each([
    [null, ""],
    [RIGHT, "Found right"],
    [WRONG, "Found wrong"],
    [nothing, "Nothing broke"],
    [inTurn(6), "Moved to turn 6"],
    [inTurn(2), "Found wrong"],
  ])("stand short in a row: %#", (word, expected) => {
    expect(rowWords(word, 2)).toBe(expected);
  });

  it("count the checked ones at the head of a list", () => {
    expect(tally({ total: 9, right: 8 }, 108)).toBe(
      "9 of 108 checked, 8 right",
    );
    expect(tally({ total: 1200, right: 1000 }, 8119)).toBe(
      "1,200 of 8,119 checked, 1,000 right",
    );
    expect(tally({ total: 0, right: 0 }, 108)).toBe("");
    expect(tally(null, 108)).toBe("");
  });
});

describe("people's words on an open conversation", () => {
  const model = readConversation(refund());
  const read = (list, can = true) =>
    readVerdict(model, {
      list,
      newest: list[0] ?? null,
      mine: list.find((one) => one.mine) ?? null,
      can,
    });

  it("quiet the reading's place and name the person's", () => {
    const verdict = read([by("Asha", inTurn(2)), mine(RIGHT)]);
    expect(verdict).toMatchObject({
      wrong: true,
      quiet: true,
      broke: 1,
      at: 2,
      by: "Asha",
      can: true,
      places: true,
    });
    expect(brokeNow(model, verdict)).toBe(2);
    expect(hereWords(model, 1, verdict)).toBe("The reading says it broke here");
    expect(hereWords(model, 2, verdict)).toBe("Broke here, by Asha");
    expect(turnName(model, model.turns[0], verdict)).toMatch(
      /, where the reading says it broke$/,
    );
    expect(turnName(model, model.turns[1], verdict)).toMatch(
      /, broke here, by Asha$/,
    );
  });

  it("leave everything as it is without one", () => {
    const verdict = read([]);
    expect(verdict).toMatchObject({ wrong: false, quiet: false, at: null });
    expect(brokeNow(model, verdict)).toBe(1);
    expect(hereWords(model, 1, verdict)).toBe("Broke here");
    expect(turnName(model, model.turns[0])).toMatch(/, broke here$/);
  });

  it("go nowhere when nothing broke, or the turn is not there", () => {
    expect(brokeNow(model, read([by("Asha", nothing)]))).toBeNull();
    const far = read([by("Asha", inTurn(40))]);
    expect([far.quiet, far.at]).toEqual([true, null]);
  });

  it("can't be given where there is nothing to check", () => {
    const unread = readConversation(
      refund({ diagnosis: found({ by_model: false }) }),
    );
    expect(readVerdict(unread, { list: [], can: true })).toBe(UNJUDGED);
    expect(readVerdict(model, null)).toBe(UNJUDGED);
    const gone = readConversation(refund({ turns: [] }));
    const words = { list: [mine(RIGHT)], newest: mine(RIGHT), can: true };
    expect(readVerdict(gone, words)).toMatchObject({ can: false, by: "you" });
  });

  it("name no turn of a recorded call, which is one turn for the server", () => {
    const call = readConversation(
      answer([
        said(1, "user", "Hello"),
        said(1, "agent", "Hi, who is calling?"),
        said(1, "user", "Ana"),
        said(1, "agent", "Your refund is done.", { broke: true }),
      ]),
    );
    const words = { list: [mine(WRONG)], newest: mine(WRONG), can: true };
    expect(readVerdict(call, words)).toMatchObject({
      can: true,
      places: false,
      quiet: true,
    });
  });
});
