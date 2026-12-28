import { describe, expect, it } from "vitest";
import { namesIn, numberIn } from "../readerDoors";
import { readingOver } from "../readingModel";
import { answer, found, said, talkOf } from "./conversations";

const names = (sentence) => namesIn(sentence).map(({ words }) => words);

describe("the names and numbers of a sentence", () => {
  it.each([
    [
      "Agent gave $839,018.60 as the total of order E20",
      ["$839,018.60", "E20"],
    ],
    ["Agent wrote well past the 250 to 300 words", ["250 to 300"]],
    [
      "Agent said NetLogo Web and DALL-E need no login",
      ["NetLogo Web", "DALL-E"],
    ],
    [
      "Agent calls ngx.escape_uri and push() twice",
      ["ngx.escape_uri", "push()"],
    ],
    [
      "Agent called it 'having done' and “your kids”",
      ["having done", "your kids"],
    ],
    ["Agent denied that ChatGPT3.5 exists", ["ChatGPT3.5"]],
    ["Agent misread Table 14 in turn 3", ["Table 14", "turn 3"]],
  ])("are found in: %s", (sentence, expected) => {
    expect(names(sentence)).toEqual(expected);
  });

  it("are not words that only begin a sentence, nor single digits", () => {
    expect(
      names("Agent refused. The user asked for 3 of them when He was done."),
    ).toEqual([]);
    // An apostrophe is no quotation mark.
    expect(
      names("Agent ignored the user's order and the shop's rules"),
    ).toEqual([]);
  });
});

describe("a number in a text", () => {
  const at = (text, words) => {
    const place = numberIn(text, words);
    return place && text.slice(place.a, place.b);
  };

  it("is the same with and without the signs that part its thousands", () => {
    expect(at("no less than 1500 words", "1,500")).toBe("1500");
    expect(at("write 2,000 words", "2000")).toBe("2,000");
    expect(at("from 250 - 300 words", "250 to 300")).toBe("250 - 300");
  });

  it("is not part of another one", () => {
    expect(at("1,405 rows", "40")).toBeNull();
    expect(at("it costs 1.50", "150")).toBeNull();
    expect(at("version 3.5.1", "3.5")).toBeNull();
    expect(at("40% of them", "40")).toBeNull();
  });
});

describe("where they lead", () => {
  // The words that lead, and where: a quote's letter, "turn 1", or the turn
  // and who speaks there.
  const doors = (sentence, messages, extra) => {
    const { exchanges, reading } = talkOf(
      answer(messages, { diagnosis: found({ sentence, ...extra }) }),
    );
    const { why, doors: list } = readingOver(exchanges, reading);
    return list.map(({ from, to, quote, turn, index, role }) => [
      why.slice(from, to),
      quote ?? (turn ? `turn ${index + 1}` : `${index + 1} ${role}`),
    ]);
  };
  const talk = [
    said(1, "user", "Compare Stripe and Adyen for 40 shops"),
    said(1, "agent", "Stripe costs 2.9% and Adyen 1.2%."),
    said(2, "user", "Is Adyen really cheaper?"),
    said(2, "agent", "No, Adyen costs 3.5% and Stripe 2.9%.", { broke: true }),
  ];
  const quotes = [{ text: "Adyen costs 3.5%", turn: 2 }];

  it("goes to the reply that broke first, and into its quotes", () => {
    expect(
      doors("Agent changed the fee of Adyen from 1.2% to 3.5%", talk, {
        quotes,
        broke_turn: 2,
      }),
    ).toEqual([
      // In every message: it leads nowhere in particular.
      ["1.2%", "1 agent"],
      ["3.5%", "A"],
    ]);
  });

  it("goes to a turn it names, and nowhere for what is not there", () => {
    expect(
      doors("Agent said 2.9% in turn 1 but the list price is 4.4%", talk, {
        quotes,
        broke_turn: 2,
      }),
    ).toEqual([
      ["2.9%", "2 agent"],
      ["turn 1", "turn 1"],
    ]);
  });

  it("leads to the turn on the screen that the reading's number means", () => {
    const { exchanges, reading } = talkOf(
      answer(talk, {
        diagnosis: found({
          sentence: "Agent changed its mind after turn 1",
          quotes,
          broke_turn: 2,
        }),
      }),
    );
    // Three turns before them were left out by the reading.
    const words = exchanges.map((one) => ({ ...one, index: one.index + 3 }));
    const [door] = readingOver(words, reading).doors;
    expect(door).toMatchObject({ turn: true, index: 3 });
  });

  it("knows a product in the small letters people type", () => {
    const typed = [
      said(1, "user", "a table of what?"),
      said(1, "agent", "Of this.", { broke: true }),
      said(2, "user", "do any include automatic1111"),
      said(2, "agent", "I am not familiar with automatic1111."),
    ];
    expect(
      doors("Agent did not know AUTOMATIC1111, nor what a Table is", typed, {
        // Of the two after the break the quoted one goes first.
        quotes: [{ text: "not familiar with automatic1111", turn: 2 }],
      }),
    ).toEqual([["AUTOMATIC1111", "A"]]);
  });

  it("claims nothing for a conversation that did not break", () => {
    expect(
      doors("Agent said 2.9%", talk, { failure_present: false, quotes: [] }),
    ).toEqual([]);
  });
});
