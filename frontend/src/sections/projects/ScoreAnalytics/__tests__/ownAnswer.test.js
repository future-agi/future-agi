import { describe, expect, it } from "vitest";
import {
  allDifferences,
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

describe("one list of all differences", () => {
  const says = (who, vote) => ({
    score_source: who === "user" ? "end_user" : "human",
    annotator_id: who === "user" ? null : who,
    value: null,
    values: [].concat(vote),
  });
  const on = (id, votes, majority = null) => ({
    ...entry(id, { majority }),
    answers: Object.entries(votes).map(([who, vote]) => says(who, vote)),
  });
  const stand = (reviewers, endUsers) =>
    allDifferences(
      { differences: reviewers },
      endUsers && { differences: endUsers },
    ).map(({ item, standing, answers }) => [
      item.trace_id,
      standing,
      answers.length,
    ]);
  const most = { value: null, values: ["down"], n: 2 };

  it("holds a thing once, with the end user's answer where there is one", () => {
    expect(
      stand(
        [
          on("tied", { asha: "up", ben: "down" }),
          on("both", { asha: "up", ben: "down" }),
          on("most", { asha: "up", ben: "down", mei: "down" }, most),
        ],
        [
          // Two of the three say down, but only one of the two reviewers.
          on("both", { asha: "up", ben: "down", user: "down" }, most),
          on("alone", { ben: "down", user: "up" }),
        ],
      ),
    ).toEqual([
      ["tied", "open", 2],
      ["both", "open", 3],
      ["most", "settled", 3],
      ["alone", "opposed", 2],
    ]);
    expect(stand([on("tied", { asha: "up", ben: "down" })], null)).toEqual([
      ["tied", "open", 2],
    ]);
  });

  it("reads the choices of one answer in any order", () => {
    const user = "Wrong";
    expect(
      stand(
        [],
        [on("same", { asha: ["Slow", "Rude"], ben: ["Rude", "Slow"], user })],
      ),
    ).toEqual([["same", "opposed", 3]]);
    // Reviewers who differ are in the list of the reviewers, which is cut.
    expect(
      stand([], [on("cut", { asha: ["Slow"], ben: ["Rude"], user })]),
    ).toEqual([]);
  });
});

describe("the differences that wait for the reader", () => {
  const list = [
    {
      ...entry("settled", { by: ["asha", "ben", "mei"] }),
      standing: "settled",
    },
    { ...entry("opposed", { by: ["ben", null] }), standing: "opposed" },
    { ...entry("mine", { by: ["asha", "me"] }), standing: "open" },
    { ...entry("first"), standing: "open" },
    { ...entry("second"), standing: "open" },
  ];

  it("come first, in the order they had", () => {
    expect(ids(inOrder(list, "me"))).toEqual([
      "first",
      "second",
      "mine",
      "opposed",
      "settled",
    ]);
    // Nobody signed in has answered none.
    expect(ids(inOrder(list, undefined))).toEqual([
      "mine",
      "first",
      "second",
      "opposed",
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
