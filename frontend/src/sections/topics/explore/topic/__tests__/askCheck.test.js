import { describe, expect, it } from "vitest";
import { askCheck } from "../topicPageModel";

// ask.js:1282-1305 (questionFor, ask-check-topic): what "Ask about it"
// asks of each conversation, and what Track as topic names the answers.
describe("the question Ask about it starts with", () => {
  it("is the one Topics wrote with the root cause, with its names", () => {
    const check = askCheck({
      name: "Refund status",
      lens: "want",
      rootCause: {
        text: "Refunds are marked done while the tool says pending.",
        question:
          "Did the agent say a refund was done while the tool said pending?",
        track: ["said done while pending", "status reported correctly"],
      },
    });
    expect(check).toEqual({
      question:
        "Did the agent say a refund was done while the tool said pending?",
      problem: "Yes",
      writtenFrom: "root_cause",
      trackNames: ["said done while pending", "status reported correctly"],
    });
    // Without its own names, the found / not found ones.
    const unnamed = askCheck({
      name: "Refund status",
      lens: "want",
      rootCause: { question: "Did the agent say it was done?", track: ["x"] },
    });
    expect(unnamed.trackNames).toEqual(["problem found", "no problem found"]);
  });

  it("is written from the grouping when the root cause wrote none", () => {
    expect(
      askCheck({ name: "Refund status", lens: "want", rootCause: {} }),
    ).toEqual({
      question: "Did the user get “Refund status” done?",
      problem: "No",
      writtenFrom: "resolution",
      trackNames: ["done", "not done"],
    });
    expect(askCheck({ name: "Frustrated", lens: "feel" })).toMatchObject({
      question: "Was the user frustrated by the end?",
      problem: null,
    });
    // A voice project asks about the caller.
    expect(
      askCheck({ name: "Reschedule", lens: "want", one: "call" }).question,
    ).toBe("Did the caller get “Reschedule” done?");
    expect(
      askCheck({ name: "Frustrated", lens: "feel", one: "call" }).question,
    ).toBe("Was the caller frustrated by the end?");
    expect(
      askCheck({ name: "Tool failed", lens: "short", one: "call" }),
    ).toEqual({
      question: "Does this call show “Tool failed”?",
      problem: "Yes",
      writtenFrom: null,
      trackNames: ["problem found", "no problem found"],
    });
  });
});
