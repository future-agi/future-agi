import { describe, expect, it } from "vitest";
import { problemAnswer, problemInWords } from "../problemAnswer";

describe("the answer Track as topic counts", () => {
  it("takes the answer in focus first", () => {
    expect(
      problemAnswer({ focus: "Yes", question: "Was the issue resolved?" }),
    ).toBe("Yes");
  });

  it("takes the answer the run's origin names", () => {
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
