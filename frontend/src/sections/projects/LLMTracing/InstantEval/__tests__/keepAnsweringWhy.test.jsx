import { describe, it } from "vitest";

// Keep answering turns a run into a live task, which has no Ask run: the
// explainer reads an answer's share from a finished run only, and the server
// refuses a live task as an Ask answer (test_why_ask_answer.py). Its card
// offers "Why?" once a live answer series exists, which is separate work;
// the button itself is covered in keepAnswering.test.jsx.
describe("Keep answering", () => {
  it.todo("offers Why? on the live answer sparkline when its share moved");
});
