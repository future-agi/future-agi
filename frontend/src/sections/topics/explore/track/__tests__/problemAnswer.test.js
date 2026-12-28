import { describe, expect, it } from "vitest";
import { problemAnswer, problemInWords } from "../problemAnswer";

describe("the answer Track as topic counts", () => {
  it("takes the answer in focus first", () => {
    expect(
      problemAnswer({ focus: "Yes", question: "Was the issue resolved?" }),
    ).toBe("Yes");
  });

  it("takes the answer named for the question", () => {
    expect(
      problemAnswer({ origin: "Yes", question: "Did this trace stop?" }),
    ).toBe("Yes");
  });

  // QA: with nothing in focus, "No" was always tracked, which for this
  // question added the healthy sessions to Where AI falls short.
  it("reads a question about what went wrong as Yes being the problem", () => {
    expect(
      problemAnswer({
        question:
          "Did the agent say the refund was done while the tool said pending?",
      }),
    ).toBe("Yes");
    expect(
      problemAnswer({ question: "Did the assistant give a wrong price?" }),
    ).toBe("Yes");
    expect(problemAnswer({ question: "Did the tool call fail?" })).toBe("Yes");
  });

  it("reads a word that can go either way as nothing", () => {
    expect(
      problemAnswer({
        question: "Did it resolve the issue without escalating?",
      }),
    ).toBe("No");
    expect(
      problemAnswer({
        question: "Did the agent repeat the order number back?",
      }),
    ).toBe("No");
  });

  it("reads a question about what went right as No being the problem", () => {
    expect(
      problemAnswer({
        question: "Did the assistant resolve the customer's issue?",
      }),
    ).toBe("No");
    expect(problemAnswer({ question: "Was the issue resolved?" })).toBe("No");
    expect(problemAnswer({})).toBe("No");
  });

  it("reads what went right, asked the other way round, as Yes being the problem", () => {
    [
      "Did the conversation end without the issue being resolved?",
      "Was the issue not resolved?",
      "Was the agent never helpful?",
      "Was the agent unable to resolve the issue?",
      "Is this something the agent cannot resolve?",
    ].forEach((question) => {
      expect(problemInWords(question)).toBe("Yes");
      expect(problemAnswer({ question })).toBe("Yes");
    });
    // Asked as a doubt, the words leave it open.
    expect(problemInWords("Didn't the assistant resolve it?")).toBeNull();
    // A negation that is not said of what went right changes nothing.
    [
      "Did it resolve the issue without the user having to correct it?",
      "Did it not only answer but resolve the issue?",
      "Did it answer without errors and resolve the issue?",
      "Was it resolved before the user had to call back?",
    ].forEach((question) => expect(problemInWords(question)).toBe("No"));
  });

  // "Yes" is the good answer to the first two: read as the bad one, it was
  // drawn red and Track as topic counted the healthy sessions.
  it("reads what someone has to put right as nothing", () => {
    [
      "Did the agent answer without the user having to correct it?",
      "Did the user never have to correct the agent?",
      "Did the user have to correct the agent?",
      "Did the agent answer without needing the user to correct it?",
      "Did the agent answer without the user having to resolve it alone?",
    ].forEach((question) => {
      expect(problemInWords(question)).toBeNull();
      expect(problemAnswer({ question })).toBe("No");
    });
    expect(problemInWords("Did it manage to correctly book the slot?")).toBe(
      "No",
    );
  });

  it("reads a request that was got done as No being the problem", () => {
    const question = "Did the user get “Cancel subscription” done?";
    expect(problemInWords(question)).toBe("No");
  });

  it("does not read a topic's name or pass rule as what is asked", () => {
    const named =
      "Did the agent avoid “Said it was done but the tool failed” in this session? It passes when: The session does not show “Said it was done but the tool failed”.";
    expect(problemAnswer({ question: named })).toBe("No");
    const ruled =
      "Did the agent get this right for “Refund status”? It passes when: It never gives a wrong date.";
    expect(problemAnswer({ question: ruled })).toBe("No");
  });

  it("says nothing of a question that is neither", () => {
    expect(problemInWords("Is this a repeat customer?")).toBeNull();
    expect(problemInWords("Was it resolved?")).toBe("No");
    expect(problemInWords("Did the tool call fail?")).toBe("Yes");
  });

  it("never tracks an error or skipped answer", () => {
    expect(
      problemAnswer({
        focus: "__error__",
        question: "Was the issue resolved?",
      }),
    ).toBe("No");
  });
});
