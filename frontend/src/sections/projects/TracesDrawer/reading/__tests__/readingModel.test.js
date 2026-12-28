import { describe, expect, it } from "vitest";
import { lettersOf, placeOf } from "../../reader/conversationModel";
import { readingOver } from "../readingModel";
import {
  answer,
  called,
  found,
  long,
  refund,
  said,
  talkOf,
} from "./conversations";

const lay = (data, options) => {
  const { exchanges, reading } = talkOf(data);
  return readingOver(exchanges, reading, options);
};
const where = ({ at }) => at && [at.index, at.role];
const by = (name, word) => ({
  verdict: "wrong",
  nothing_broke: false,
  turn: null,
  by: { id: name, name },
  mine: false,
  at: "2026-12-26T14:02:00Z",
  ...word,
});

describe("a reading laid over the words", () => {
  it("is nothing where no model read the conversation", () => {
    [null, undefined, found({ by_model: false })].forEach((diagnosis) => {
      expect(lay(refund({ diagnosis }))).toBeNull();
    });
  });

  it("finds the turn that broke by its trace, whatever number it has", () => {
    // The words count from the first trace, the reading left two of them out.
    const { exchanges, reading } = talkOf(long(12, 5));
    const words = exchanges.map((one) => ({ ...one, index: one.index + 2 }));
    const over = readingOver(words, reading);
    expect(over.broke).toMatchObject({ traceId: "t-5", index: 6 });
    expect(over.brokeAt).toBe(6);
    expect(over.turns.get(6).here.text).toBe("Broke here");
    expect(over.turns.get(6).tag).toEqual({ text: "broke", red: true });
    expect(over.quotes[0].at).toMatchObject({ index: 6, traceId: "t-5" });
  });

  it("ties a quote to the reply that broke, whatever turn it was noted under", () => {
    const over = lay(
      refund({
        diagnosis: found({
          quotes: [
            { text: "Is it really done?", turn: 0 },
            { text: "Your refund is done.", turn: 2 },
          ],
        }),
      }),
    );
    // The letters follow the order of the conversation.
    expect(over.quotes.map((v) => [v.n, ...where(v), v.red])).toEqual([
      ["A", 0, "agent", true],
      ["B", 1, "user", false],
    ]);
    expect(lettersOf(over.turns.get(1))).toEqual(["B"]);
    expect(placeOf(over, "B")).toMatchObject({ index: 1, message: 0 });
    // The reply to what the user objected is the best witness.
    expect(over.turns.get(1).answers).toBe(true);
  });

  it("marks nothing as broken where the reading found no failure", () => {
    const quotes = [{ text: "Your refund is done.", turn: 1, broke: true }];
    const diagnosis = found({ failure_present: false, broke_turn: 1, quotes });
    const over = lay(refund({ outcome: "resolved", diagnosis }));
    expect(over).toMatchObject({ failed: false, broke: null, brokeAt: null });
    expect(over.quotes[0]).toMatchObject({ n: "A", red: false });
    expect(over.turns.get(0)).toMatchObject({ here: null, tag: null });
  });

  it("marks the same words said again, and drops a quote inside another", () => {
    const over = lay(
      answer(
        [
          said(1, "user", "Refund it"),
          said(1, "agent", "Your refund is done. Bye."),
          said(2, "user", "Really?"),
          said(2, "agent", "Your refund is done. It is."),
        ],
        {
          diagnosis: found({
            quotes: [
              { text: "Your refund is done.", turn: 1 },
              { text: "refund is done", turn: 1 },
            ],
          }),
        },
      ),
    );
    expect(over.quotes).toHaveLength(1);
    expect(over.quotes[0].also.map((place) => place.index)).toEqual([1]);
    const [again] = over.turns.get(1).marks.get(1);
    expect(again).toMatchObject({ n: "A", red: false });
  });

  it("says where the words of a quote are not", () => {
    const quotes = [
      { text: "All of these need a paid account.", turn: 1 },
      { text: "<EMAIL_ADDRESS>", turn: 1 },
      { text: "words of a turn that is not loaded", turn: 9 },
    ];
    const data = refund({ diagnosis: found({ quotes }) });
    data.exchanges.push({ turn: 9, trace_id: "t-9", started_at: null });
    expect(lay(data).quotes.map((v) => [v.at, v.replaced, v.away])).toEqual([
      [null, false, null],
      [null, true, null],
      [null, false, "t-9"],
    ]);
  });

  it("knows a quote by its letters alone, and says that it is not exact", () => {
    const quotes = [{ text: "Your refund is done!", turn: 1 }];
    const [one] = lay(refund({ diagnosis: found({ quotes }) })).quotes;
    expect(one).toMatchObject({ exact: false, red: true });
  });

  it("finds a quote in what a tool gave back, once that was read", () => {
    const quotes = [{ text: "pending", turn: 1 }];
    const { exchanges, reading } = talkOf(
      refund({ diagnosis: found({ quotes }) }),
    );
    const [first, second] = exchanges;
    const [ask, tool, reply] = first.messages;
    const words = [{ ...first, messages: [ask, reply] }, second];
    expect(readingOver(words, reading).quotes[0].at).toBeNull();
    const calls = new Map([["t-1", [tool.tool]]]);
    const over = readingOver(words, reading, { calls });
    expect(over.quotes[0].at).toMatchObject({ index: 0, call: 0 });
    expect(over.turns.get(0).callMarks.get(0)[0].n).toBe("A");
    // The list says what the reply rests on.
    expect(over.turns.get(0).proof).toBe(
      'refund.create: {"status": "pending"}',
    );
  });
});

describe("the line above the reply that broke", () => {
  const lineOf = (...quotes) => {
    const over = lay(refund({ diagnosis: found({ quotes }) }));
    const { here } = over.turns.get(0);
    return {
      red: here.red,
      notes: here.notes.map(
        ({ text, to, rest = "" }) => `${text}${to?.text ?? ""}${rest}`,
      ),
    };
  };
  const user = { text: "Is it really done?", turn: 2 };
  const agent = { text: "Yes, it is done.", turn: 2 };

  it("says nothing more where a quote is from it", () => {
    expect(lineOf({ text: "Your refund is done.", turn: 1 })).toEqual({
      red: true,
      notes: [],
    });
  });

  it("says where the quotes are when none is, and is not red then", () => {
    expect(lineOf(user)).toEqual({
      red: false,
      notes: [
        "The reading quotes no words of this reply. Quote A is in turn 2.",
      ],
    });
    // The agent's words go before the user's.
    expect(lineOf(user, agent).notes[0]).toContain("Quote B is in turn 2");
    // What was asked in that turn bears it out: something was missing.
    expect(lineOf(user, { text: "please refund one", turn: 1 })).toMatchObject({
      red: true,
    });
  });

  it("has the same colour in the list of the turns as above the reply", () => {
    const tag = (quotes, more) =>
      lay(refund({ diagnosis: found({ quotes }), ...more })).turns.get(0).tag;
    expect(tag([user])).toEqual({
      text: "broke",
      red: false,
      tip: "The reading says it broke here. None of its quotes was found in this turn.",
    });
    expect(tag([{ text: "Your refund is done.", turn: 1 }]).red).toBe(true);
    // A person who names the same turn bears it out.
    expect(tag([user], { verdicts: [by("Asha", { turn: 1 })] })).toEqual({
      text: "broke, by Asha",
      red: true,
    });
  });

  it("says nothing of a quote that was not found, for it may be of this reply", () => {
    expect(
      lineOf({ text: "Words that are nowhere here", turn: 1 }).notes,
    ).toEqual([]);
  });

  it("marks what the user repeats of a reply no quote is from", () => {
    const steps =
      "Go to Settings, then Billing, and press the Sync button twice in a row.";
    const over = lay(
      answer(
        [
          said(1, "user", "It does not sync"),
          said(1, "agent", `Sure. ${steps} Bye.`),
          said(2, "user", `I did "${steps}" and nothing happens`),
          said(2, "agent", "Try again."),
        ],
        {
          diagnosis: found({
            quotes: [{ text: "nothing happens", turn: 2 }],
          }),
        },
      ),
    );
    const { marks, here } = over.turns.get(0);
    expect(marks.get(1)[0]).toMatchObject({ n: null, red: false });
    expect(marks.get(1)[0].q).toContain("press the Sync button twice in a row");
    expect(here.red).toBe(true);
    expect(here.notes[0]).toMatchObject({ to: { index: 1, at: "ask" } });
  });

  it("gives the stored reason only where the reading has no sentence", () => {
    const reason = (extra) =>
      lay(refund({ diagnosis: found(extra) })).turns.get(0).here.reason;
    expect(reason({})).toBe("");
    expect(reason({ sentence: "" })).toBe(
      "claimed an action that did not happen",
    );
    expect(reason({ sentence: "", mode: "refund claimed too early" })).toBe("");
  });

  it("stands where the reply would be when there is none", () => {
    const data = refund();
    data.turns = data.turns.filter(
      ({ turn, role }) => turn !== 1 || role !== "agent",
    );
    const over = lay(data);
    expect(over.broke).toMatchObject({ index: 0, message: null });
    expect(over.turns.get(0).here).toMatchObject({
      message: null,
      reason: "the agent did not answer",
      red: true,
    });
  });
});

describe("where it broke", () => {
  it("is nowhere for a turn that is not named, or whose trace is not known", () => {
    [null, 9].forEach((turn) => {
      const over = lay(refund({ diagnosis: found({ broke_turn: turn }) }));
      expect(over).toMatchObject({ failed: true, broke: null, brokeAt: null });
    });
  });

  it("is known by its trace while its turn is not loaded", () => {
    const { exchanges, reading } = talkOf(long(12, 9));
    const over = readingOver(exchanges.slice(0, 3), reading);
    expect(over.broke).toMatchObject({ traceId: "t-9", index: null });
    expect(over.brokeAt).toBeNull();
    expect(over.quotes[0]).toMatchObject({ at: null, away: "t-9" });
  });

  it("is told by its quotes until the server has said which trace it is", () => {
    const { exchanges, reading } = talkOf(long(12, 5));
    const row = { ...reading, named: [], partial: true };
    expect(readingOver(exchanges, row).broke).toMatchObject({ index: 4 });
    // Words of the user alone do not tell it.
    const quotes = [{ text: "Question 5", turn: 5 }];
    const diagnosis = { ...reading.diagnosis, quotes };
    expect(readingOver(exchanges, { ...row, diagnosis }).broke).toBeNull();
    // Nor do words the agent said in several turns.
    const often = [{ text: "It goes on with more words", turn: 5 }];
    const by5 = (list) =>
      readingOver(exchanges, {
        ...row,
        diagnosis: { ...reading.diagnosis, quotes: list },
      }).broke;
    expect(by5(often)).toBeNull();
    expect(by5([...often, { text: "Answer 5.", turn: 5 }])).toMatchObject({
      index: 4,
    });
  });

  it("is a turn of a recorded call by the words quoted, for all are one trace", () => {
    const over = lay(
      answer(
        [
          said(1, "user", ""),
          said(1, "agent", "Hello, how can I help?"),
          said(1, "user", "Where is my order?"),
          said(1, "agent", "It has left the shop."),
          said(1, "user", "It has not"),
        ],
        {
          diagnosis: found({
            quotes: [{ text: "It has left the shop.", turn: 1 }],
          }),
        },
      ),
    );
    expect(over.brokeAt).toBe(1);
    expect(over.turns.get(1).tag.text).toBe("broke");
  });

  it("says over a turn of a long call how many messages are missing", () => {
    const over = lay(
      answer([
        said(1, "user", "Refund it"),
        said(1, "agent", "Your refund is done."),
        said(1, "user", "Bye", { omitted_before: 12 }),
      ]),
    );
    expect(over.turns.get(1).above).toBe(
      "12 messages before this are not shown here, nor counted among the turns.",
    );
    expect(over.turns.get(0).above).toBeNull();
  });

  it("says from which turn on nothing was read", () => {
    const over = lay(
      refund({ diagnosis: found({ read_at: "2026-12-20T09:00:30Z" }) }),
    );
    expect(over.lateFrom).toBe(1);
    expect(over.turns.get(1).above).toBe(
      "What follows came after the reading.",
    );
    expect(lay(refund()).lateFrom).toBeNull();
  });
});

describe("what people say of it", () => {
  const checked = (word) => lay(refund({ verdicts: [by("Asha", word)] }));

  it("quiets the reading's place, and nothing moves in the page", () => {
    const over = checked({});
    expect(over.brokeAt).toBeNull();
    expect(over.quotes[0].red).toBe(false);
    expect(over.turns.get(0).here).toMatchObject({
      text: "The reading says it broke here",
      red: false,
    });
    expect(over.turns.get(0).tag).toMatchObject({
      text: "AI: broke",
      red: false,
    });
  });

  it("names the person's place beside it", () => {
    const over = checked({ turn: 2 });
    expect(over.brokeAt).toBe(1);
    expect(over.turns.get(1).here).toMatchObject({
      message: 1,
      text: "Broke here, by Asha",
      red: true,
    });
    expect(over.turns.get(1).tag).toEqual({
      text: "broke, by Asha",
      red: true,
    });
  });

  it("keeps the place where only the reason was another one", () => {
    const over = checked({ turn: 1 });
    expect(over.brokeAt).toBe(0);
    expect(over.turns.get(0).here).toMatchObject({
      text: "Broke here, by Asha",
      red: true,
    });
  });

  it("goes nowhere when nothing broke, or the turn is not loaded", () => {
    expect(checked({ nothing_broke: true }).brokeAt).toBeNull();
    expect(checked({ turn: 40 }).brokeAt).toBeNull();
    expect(checked({ verdict: "right" }).brokeAt).toBe(0);
  });
});

it("rests a reply on the last call that gave something", () => {
  const over = lay(
    answer([
      said(1, "user", "Fix it"),
      called(1, "run", "{}", "3 tests passed\nin 2 s"),
      called(1, "lint", "{}", "", { error: "no such file" }),
      said(1, "agent", "Your refund is done."),
    ]),
  );
  expect(over.turns.get(0).proof).toBe("run: 3 tests passed");
});
