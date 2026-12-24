import { describe, expect, it, vi } from "vitest";

vi.mock(
  "src/sections/projects/LLMTracing/InstantEval/page/askPopulation",
  () => ({ MAX_HANDOVER: 2 }),
);

import {
  checkEverySeed,
  checkQuestion,
  newReportSeed,
  reportTopicPath,
  topicBack,
} from "../topicHandoffs";

const ROWS = [
  { unit_id: "u1", time: "t1", user_id: "a" },
  { unit_id: "u2", time: "", user_id: "" },
  { unit_id: "u3", time: "t3", user_id: "c" },
];
const TOPIC = { id: "t", name: "Refund status", level: 1 };
const CAUSE =
  "The agent says a refund is done while the refund tool still says pending.";

describe("the topic hand-off seeds", () => {
  it("opens a new report on the topic's sessions, as the topic page did", () => {
    expect(newReportSeed(TOPIC, ROWS)).toEqual({
      unit: "sessions",
      population: [
        { id: "u1", time: "t1", user_id: "a" },
        { id: "u2", time: "", user_id: "" },
      ],
      question: "Why do sessions end up in “Refund status”?",
      label: "Refund status",
      source: "Topics: Refund status",
    });
  });

  it("checks the topic's sessions, capped, with a question from its root cause", () => {
    const seed = checkEverySeed(
      { ...TOPIC, insight: { root_cause: `  ${CAUSE}  ` } },
      ROWS,
    );
    expect(seed).toMatchObject({
      unit: "sessions",
      source: "Topics",
      label: "Topic is Refund status · 2 sessions",
      questions: [
        {
          question: `Does this session show the cause found for “Refund status”? ${CAUSE}`,
          answerType: "yes_no",
        },
      ],
    });
    // The topic's own sessions, never the report's whole scope.
    expect(seed.population.map((row) => row.id)).toEqual(["u1", "u2"]);
    expect(seed).not.toHaveProperty("filters");
    expect(seed).not.toHaveProperty("window");
    // The composer's ⓘ says the question came from the root cause.
    expect(seed.writtenFrom).toBe("root_cause");
    expect(seed.problem).toBe("Yes");
    expect(checkEverySeed(TOPIC, ROWS)).not.toHaveProperty("writtenFrom");
  });

  it("asks whether a session is about the topic when it has no root cause", () => {
    expect(checkQuestion(TOPIC)).toBe("Is this session about “Refund status”?");
    expect(checkQuestion({ ...TOPIC, insight: { root_cause: " " } })).toBe(
      "Is this session about “Refund status”?",
    );
    expect(checkEverySeed(TOPIC, ROWS.slice(0, 1))).toMatchObject({
      label: "Topic is Refund status · 1 session",
      questions: [{ question: "Is this session about “Refund status”?" }],
    });
  });

  it("cuts a very long root cause so the question stays short enough", () => {
    const question = checkQuestion({
      ...TOPIC,
      insight: { root_cause: "x".repeat(5000) },
    });
    expect(question.length).toBeLessThan(2000);
    expect(question.endsWith("…")).toBe(true);
  });
});

describe("a report topic's address", () => {
  it("asks for the report's page when live Topics is on in this app", () => {
    expect(reportTopicPath("p1", "want", "c1", true)).toBe(
      "/dashboard/insights/p1/topics/want/c1?source=report",
    );
    expect(reportTopicPath("p1", "want", "c1", false)).toBe(
      "/dashboard/insights/p1/topics/want/c1",
    );
    const back = topicBack("p1", { id: "short" }, { id: "c2" }, "From", true);
    expect(back).toEqual({
      label: "Back to topic",
      href: "/dashboard/insights/p1/topics/short/c2?source=report",
      from: "From",
    });
  });
});
