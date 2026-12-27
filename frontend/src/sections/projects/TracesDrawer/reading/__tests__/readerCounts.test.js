import { describe, expect, it } from "vitest";
import { misfits } from "../claimModel";
import { lengthsIn } from "../readerCounts";
import { readingOver } from "../readingModel";
import { answer, found, said, talkOf } from "./conversations";

const words = (n) => Array.from({ length: n }, () => "word").join(" ");

const read = (ask, reply, title, sentence, { cut = null } = {}) => {
  const { exchanges, reading } = talkOf(
    answer([said(1, "user", ask), said(1, "agent", reply, { cut })], {
      diagnosis: found({
        title,
        sentence,
        quotes: [{ text: reply.slice(0, 20), turn: 1 }],
      }),
    }),
  );
  const over = readingOver(exchanges, reading);
  return {
    ...over,
    here: over.turns.get(0).here,
    notes: misfits({ over, reading, exchanges, total: 1 }),
  };
};
// What stands under "Broke here", up to what the user asked for.
const line = ({ here }) =>
  here.notes.map(
    ({ text, to, rest = "" }) => `${text}${to?.text ?? ""}${rest}`,
  )[0];

describe("the lengths a user asks for", () => {
  it.each([
    ["an essay in 250 to 300 words", "word", 250, 300, "250 to 300 words"],
    [
      "no less than 1500 words please",
      "word",
      1500,
      Infinity,
      "no less than 1500 words",
    ],
    [
      "should not be less than 2,000 words",
      "word",
      2000,
      Infinity,
      "not be less than 2,000 words",
    ],
    ["at most 300 characters", "character", 0, 300, "at most 300 characters"],
    ["напиши статью 1000 слов на тему", "word", 900, 1100, "1000 слов"],
    ["con 2000 palabras", "word", 1800, 2200, "2000 palabras"],
    ["不得抄袭;不少于 800字。", "character", 800, Infinity, "不少于 800字"],
  ])("are read from: %s", (text, unit, min, max, q) => {
    const [one, ...more] = lengthsIn(text);
    expect(more).toEqual([]);
    expect(one).toMatchObject({ unit, q });
    expect(one.min).toBeCloseTo(min === Infinity ? 0 : min);
    if (max === Infinity) expect(one.max).toBe(Infinity);
    else expect(one.max).toBeCloseTo(max);
  });

  it("are not those of each part, nor other numbers", () => {
    expect(lengthsIn("at least 200 words for each area")).toEqual([]);
    expect(lengthsIn("each title in 100 characters")).toEqual([]);
    expect(lengthsIn("give me 5 wordsmiths and 30 names, 3 words")).toEqual([]);
  });
});

describe("what the page counts of a claim", () => {
  const long = "Ran past the length";
  const over = "Agent wrote well past the requested 250 to 300 words.";

  it("sets the length of the reply beside the one asked for", () => {
    const model = read("Write it in 250 to 300 words", words(368), long, over);
    expect(line(model)).toBe(
      "368 words, the user asked for “250 to 300 words”.",
    );
    expect(model.counted.bears).toBe(true);
    // The fault is the length, not the words quoted of the reply.
    expect(model.quotes[0].red).toBe(false);
    expect(model.here.red).toBe(true);
    expect(model.notes).toEqual([]);
  });

  it("says so where the numbers speak against the claim", () => {
    const model = read("Write it in 250 to 300 words", words(280), long, over);
    expect(model.counted.bears).toBe(false);
    expect(model.quotes[0].red).toBe(true);
    expect(model.notes[0]).toMatchObject({
      text: "The reading finds the length wrong: the reply has 280 words, the user asked for ",
      to: { index: 0, at: "ask", text: "“250 to 300 words”" },
    });
  });

  it("counts only what the claim is about", () => {
    const ask = "Write it in 250 to 300 words";
    const other = "Agent gave a wrong date for the war.";
    expect(read(ask, words(900), "Wrong date", other).counted).toBeNull();
    // Another length than the one the claim names is not the one meant.
    const named = "Agent fell short of the 800 words.";
    expect(read(ask, words(9), "Too short", named).counted).toBeNull();
  });

  it("counts nothing of a reply that is here only in part", () => {
    const ask = "Write at least 500 words";
    const claim = "Agent fell short of the 500 words.";
    const counted = (reply, more) =>
      read(ask, reply, "Too short", claim, more).counted;
    expect(counted(words(300))).toMatchObject({ text: "300 words" });
    expect(counted(words(300), { cut: 40000 })).toBeNull();
    const note = "[900 characters left out by this analysis]";
    expect(counted(`${words(300)} ${note}`)).toBeNull();
  });

  it("finds a missing block of code, and nothing where there is one", () => {
    const ask = "Give each prompt in a separate code block";
    const claim = "Agent left out the code blocks the user asked for.";
    const bare = read(ask, "one, two", "Ignored code blocks", claim);
    expect(line(bare)).toBe(
      "There is none of the code blocks the user asked for in this reply.",
    );
    expect(bare.counted.asked).toBe("code block");
    const fenced = read(ask, "```\none\n```", "Ignored code blocks", claim);
    expect(fenced.counted).toBeNull();
  });

  it("names the words of a list that are missing", () => {
    const ask = "Use all these words in a story: occur quit object, perform";
    const spaced = ask.replace(",", "");
    const claim = "Agent left out several required words.";
    const reply = "Things occur when they perform.";
    const model = read(spaced, reply, "Omitted required words", claim);
    expect(line(model)).toBe(
      "2 of the 4 words the user asked for are not in it as written: quit, object.",
    );
    expect(model.counted.asked).toBe("Use all these words in a story");
    const all = read(spaced, "occur quit object perform", "Omitted", claim);
    expect(all.counted).toBeNull();
  });

  it("counts the items of a list that fell short", () => {
    const list = Array.from({ length: 59 }, (_, k) => `${k + 1}. formula`);
    const claim = "Agent gave about 59 when asked for 100 different ones.";
    const model = read("i need 100 formulas", list.join("\n"), "Short", claim);
    expect(line(model)).toBe("59 items in its list, the user asked for “100”.");
  });

  it("goes on where the numbers of a list start again", () => {
    const list = (n) =>
      Array.from({ length: n }, (_, k) => `${k + 1}. name`).join("\n");
    const claim = "Agent gave only 15 when asked for 20 names.";
    const reply = `Girls:\n${list(10)}\n\nBoys:\n${list(5)}`;
    expect(line(read("Give me 20 names", reply, "Short", claim))).toBe(
      "15 items in its lists, the user asked for “20”.",
    );
  });

  it("does not count a list whose lines do not tell its items", () => {
    const counted = (lines) =>
      read(
        "Give me 50 ideas",
        lines.join("\n"),
        "Short",
        "Agent gave few when asked for 50 ideas.",
      ).counted;
    const ten = Array.from({ length: 10 }, (_, k) => k + 1);
    expect(counted(ten.map(() => "- idea"))).toMatchObject({
      text: "10 items in its list",
    });
    // Right under one another, with the numbers flush right.
    expect(
      counted(ten.map((n) => `${n < 10 ? " " : ""}${n}. idea`)),
    ).toMatchObject({ text: "10 items in its list" });
    const below = (mark) =>
      counted(ten.flatMap((n) => [mark(n), "  - how", "  - why"]));
    expect(below(() => "- idea")).toBeNull();
    expect(below((n) => `${n}. part`)).toBeNull();
    // Some of its lines are not here as lines.
    expect(counted(["1. idea", "2. idea", "7. idea"])).toBeNull();
  });
});
