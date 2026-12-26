import { describe, expect, it } from "vitest";
import { extractTextFromPrompt, withPromptText } from "../common";

const image = {
  type: "image_url",
  image_url: { url: "https://files.test/menu.png", img_name: "menu.png" },
};

describe("the text of a stored message", () => {
  it.each([
    ["a list of parts", [{ type: "text", text: " Hi " }, image], "Hi "],
    ["one string", " Answer politely. ", "Answer politely."],
    // What the server gives back for a message that was saved empty.
    ["a text part without its text", [{ type: "text" }], ""],
    ["nothing", undefined, ""],
  ])("reads %s", (_, content, text) => {
    expect(extractTextFromPrompt(content)).toBe(text);
  });

  it("is replaced without dropping the attached files", () => {
    expect(
      withPromptText([{ type: "text", text: "Read this" }, image], "Read it"),
    ).toEqual([{ type: "text", text: "Read it" }, image]);
    // A file above the text stays above it, also after an empty line.
    const stored = { type: "text", text: "Read this" };
    expect(
      withPromptText([{ type: "text", text: "\n" }, image, stored], "Read it"),
    ).toEqual([image, { type: "text", text: "Read it" }]);
    expect(withPromptText("Read this", "Read it")).toEqual([
      { type: "text", text: "Read it" },
    ]);
    expect(withPromptText(undefined, "Read it")).toEqual([
      { type: "text", text: "Read it" },
    ]);
  });
});
