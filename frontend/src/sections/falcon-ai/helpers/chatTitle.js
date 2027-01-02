import truncate from "lodash/truncate";

/** The name of a new chat: the start of its first message, in whole words. */
export const chatTitle = (text) =>
  truncate(text.trim().replace(/\s+/g, " "), {
    length: 50,
    separator: " ",
    omission: "…",
  });
