import { describe, expect, it } from "vitest";
import {
  answerOf,
  inOrder,
  isSameAnswer,
  itemKey,
  nextOpen,
  onePressChoices,
  storedValue,
} from "../ownAnswer";

const entry = (id, { by = ["asha", "ben"], majority = null } = {}) => ({
  item: { source_type: "trace", trace_id: id, span_id: null, session_id: null },
  majority,
  answers: by.map((annotator_id) => ({ annotator_id })),
});
const ids = (entries) => entries.map(({ item }) => item.trace_id);

describe("an answer as the server stores it", () => {
  it.each([
    ["thumbs_up_down", { value: "up" }],
    ["star", { rating: 4 }],
    ["numeric", { value: 0 }],
    ["categorical", { selected: ["Slow", "Rude"] }],
    ["text", { text: "Too long" }],
  ])("reads and writes a %s", (type, stored) => {
    expect(storedValue(type, answerOf(type, stored))).toEqual(stored);
  });

  it("reads what the API and older writers left as the page counts it", () => {
    const stars = [{ value: 4 }, { rating: "4" }, { score: 4 }, 4, "4"];
    stars.forEach((stored) =>
      expect(answerOf("star", stored).value, JSON.stringify(stored)).toBe(4),
    );
    [
      { value: "good" },
      { rating: null, value: 4 },
      { value: "" },
      true,
    ].forEach((stored) => expect(answerOf("numeric", stored).value).toBeNull());
    expect(answerOf("thumbs_up_down", { value: "True" }).values).toEqual([
      "up",
    ]);
    expect(answerOf("thumbs_up_down", false).values).toEqual(["down"]);
    expect(answerOf("thumbs_up_down", { value: 1 }).values).toEqual([]);
    expect(answerOf("categorical", ["Slow"]).values).toEqual(["Slow"]);
    expect(answerOf("text", { value: "Too long" }).text).toBe("Too long");
    expect(answerOf("text", { text: 5 }).text).toBe("");
  });

  it("reads one choice stored without a list, and nothing from nothing", () => {
    expect(answerOf("categorical", { selected: "Slow" }).values).toEqual([
      "Slow",
    ]);
    expect(answerOf("thumbs_up_down", null).values).toEqual([]);
    expect(isSameAnswer(answerOf("star", null), null)).toBe(false);
  });
});

describe("what one press answers", () => {
  const values = (type, form, scale) =>
    onePressChoices({ type }, form, scale)?.map(
      (choice) => choice.value ?? choice.values[0],
    ) ?? null;

  it("is thumbs, stars and a few categories", () => {
    expect(values("thumbs_up_down")).toEqual(["up", "down"]);
    expect(values("star", null, { min: 1, max: 3 })).toEqual([1, 2, 3]);
    expect(values("categorical", { choices: ["Yes", "No"] })).toEqual([
      "Yes",
      "No",
    ]);
  });

  it("is not several choices, many of them, a number or words", () => {
    const choices = ["a", "b", "c", "d", "e", "f", "g"];
    expect(values("categorical", { choices })).toBeNull();
    expect(
      values("categorical", { choices: ["a", "b"], multi_choice: true }),
    ).toBeNull();
    expect(values("categorical", { choices: [] })).toBeNull();
    expect(values("numeric")).toBeNull();
    expect(values("text")).toBeNull();
  });
});

describe("the differences that wait for the reader", () => {
  const list = [
    entry("settled", { by: ["asha", "ben", "mei"], majority: { n: 2 } }),
    entry("mine", { by: ["asha", "me"] }),
    entry("first"),
    entry("second"),
  ];

  it("come first, in the order they had", () => {
    expect(ids(inOrder(list, "me"))).toEqual([
      "first",
      "second",
      "mine",
      "settled",
    ]);
    // Nobody signed in has answered none.
    expect(ids(inOrder(list, undefined))).toEqual([
      "mine",
      "first",
      "second",
      "settled",
    ]);
  });

  it("follow each other until none is left", () => {
    const entries = inOrder(list, "me");
    expect(nextOpen(entries, 0, {}, "me")).toBe(1);
    // From the end on it begins again.
    expect(nextOpen(entries, 3, {}, "me")).toBe(0);
    const given = { [itemKey(entries[0].item)]: {} };
    expect(nextOpen(entries, 1, given, "me")).toBeNull();
    // A list of comments holds no differences: nothing to go on to.
    expect(nextOpen([{ item: {} }, { item: {} }], 0, {}, "me")).toBeNull();
  });
});
