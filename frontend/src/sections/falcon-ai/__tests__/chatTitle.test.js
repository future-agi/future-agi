import { expect, it } from "vitest";
import { chatTitle } from "../helpers/chatTitle";

it.each([
  ["List my datasets", "List my datasets"],
  [
    "Which of my evaluations failed most often during the last week?",
    "Which of my evaluations failed most often during…",
  ],
  ["Two\n  lines", "Two lines"],
])("names a chat in whole words (%#)", (text, title) => {
  expect(chatTitle(text)).toBe(title);
});

it("cuts one endless word", () => {
  expect(chatTitle("x".repeat(80))).toBe(`${"x".repeat(49)}…`);
});
