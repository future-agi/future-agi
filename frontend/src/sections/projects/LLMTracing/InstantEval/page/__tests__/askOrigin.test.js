import { describe, expect, it } from "vitest";
import {
  inAppHref,
  originBack,
  originFromSeed,
  originProblem,
  runBack,
  seedSplit,
  splitParam,
  splitSides,
  splitTitle,
} from "../askOrigin";

const TOPIC_PAGE = "/dashboard/insights/p1/topics/want/t1";
const WHY_PAGE = "/dashboard/insights/p1/topics/why/e1";

describe("where a handed-over question came from", () => {
  it("is nothing for a question started here", () => {
    expect(originFromSeed(null)).toBeNull();
    expect(originFromSeed({ unit: "sessions", label: "Past 7D" })).toBeNull();
  });

  it("leads back to its topic, and checks resolution when it asks that", () => {
    const seed = {
      unit: "sessions",
      topic: { lens: "want", topicId: "t1", name: "Refund status" },
      back: { label: "Back to topic", href: TOPIC_PAGE, from: "From topic" },
      writtenFrom: "resolution",
    };
    expect(originFromSeed(seed)).toEqual({
      kind: "topic",
      label: "Refund status",
      href: TOPIC_PAGE,
      check: "resolution",
    });
    expect(
      originFromSeed({ ...seed, writtenFrom: "root_cause" }),
    ).not.toHaveProperty("check");
  });

  // ask.js:657: the topic's names go with the question they name only.
  it("keeps the topic's Track names while its one question is asked as handed", () => {
    const question =
      "Did the agent say a refund was done while the tool said pending?";
    const seed = {
      unit: "sessions",
      topic: { lens: "want", topicId: "t1", name: "Refund status" },
      back: { label: "Back to topic", href: TOPIC_PAGE, from: "From topic" },
      questions: [{ question, answerType: "yes_no" }],
      trackNames: ["said done while pending", "status reported correctly"],
    };
    expect(originFromSeed(seed, [{ question: ` ${question}` }])).toEqual({
      kind: "topic",
      label: "Refund status",
      href: TOPIC_PAGE,
      track: ["said done while pending", "status reported correctly"],
    });
    // Edited, or asked beside another question: no names.
    const edited = [{ question: "Did the agent say a refund was done?" }];
    expect(originFromSeed(seed, edited)).not.toHaveProperty("track");
    const two = [{ question }, { question: "Was the customer polite?" }];
    expect(originFromSeed(seed, two)).not.toHaveProperty("track");
    expect(originFromSeed(seed)).not.toHaveProperty("track");
  });

  it("keeps a change explanation's way back, split and problem answer", () => {
    const seed = {
      unit: "traces",
      source: "Change explanation",
      back: { label: "Back", href: WHY_PAGE, from: "From the explanation" },
      split: { lane: "prompt", value: "v-24", label: "Prompt v2.4" },
      windows: {
        before: ["2026-11-18T00:00:00Z", "2026-11-24T22:00:00Z"],
        after: ["2026-11-24T22:00:00Z", "2026-12-02T00:00:00Z"],
      },
      problem: "Yes",
    };
    expect(originFromSeed(seed)).toEqual({
      kind: "why",
      label: "The explanation",
      href: WHY_PAGE,
      split: { by: "prompt_version", value: "v-24", label: "Prompt v2.4" },
      problem: "Yes",
    });
    // No version or model: the time of the change splits it.
    expect(seedSplit({ ...seed, split: null })).toEqual({
      by: "window",
      at: "2026-11-24T22:00:00Z",
      label: "After the change",
    });
    expect(seedSplit({ split: { lane: "model", value: "gpt-4.1" } })).toEqual({
      by: "model",
      value: "gpt-4.1",
    });
  });

  it("names the Observe view it came from", () => {
    const back = {
      href: "/dashboard/observe/p1/sessions",
      from: "From Sessions",
    };
    expect(originFromSeed({ unit: "sessions", back })).toEqual({
      kind: "view",
      label: "Sessions",
      href: "/dashboard/observe/p1/sessions",
    });
  });

  it("never leads out of the app", () => {
    const back = { href: "https://example.com", from: "From Sessions" };
    expect(originFromSeed({ unit: "sessions", back })).toBeNull();
    expect(originBack({ label: "Away", href: "//example.com" })).toBeNull();
    expect(originBack({ label: "Away", href: "/\\example.com" })).toBeNull();
    expect(originBack({ label: "Away", href: "/\t/example.com" })).toBeNull();
    expect(inAppHref("/\\example.com")).toBe(false);
    expect(inAppHref(WHY_PAGE)).toBe(true);
    expect(originBack({ label: "The explanation", href: WHY_PAGE })).toEqual({
      label: "The explanation",
      href: WHY_PAGE,
    });
  });

  it("goes back to the topic a run was scoped to when it kept no origin", () => {
    const topicHref = (lens, id) =>
      `/dashboard/insights/p1/topics/${lens}/${id}`;
    const topic = { lens: "want", topic_id: "t1", name: "Refund status" };
    expect(runBack(null, topic, topicHref)).toEqual({
      label: "Refund status",
      href: TOPIC_PAGE,
    });
    // A kept origin wins over the topic.
    const why = { kind: "why", label: "The explanation", href: WHY_PAGE };
    expect(runBack(why, topic, topicHref)).toEqual({
      label: "The explanation",
      href: WHY_PAGE,
    });
    // No topic, or one without a name or lens: Ask's own way back.
    expect(runBack(null, null, topicHref)).toBeNull();
    expect(runBack(null, { ...topic, name: "" }, topicHref)).toBeNull();
    expect(runBack(null, { ...topic, lens: undefined }, topicHref)).toBeNull();
  });
});

describe("a run's split by version", () => {
  it("asks the summary for it in its own words", () => {
    expect(splitParam(null)).toBeNull();
    const origin = {
      split: { by: "prompt_version", value: "v-24", label: "x" },
    };
    expect(JSON.parse(splitParam(origin))).toEqual({
      by: "prompt_version",
      value: "v-24",
    });
  });

  it("names its sides and its problem answer", () => {
    const split = { by: "prompt_version", value: "v-24", label: "Prompt v2.4" };
    expect(splitSides(split, "sessions")).toEqual({
      with: "Prompt v2.4 sessions",
      without: "Earlier versions",
    });
    expect(splitTitle(split)).toBe("Split by prompt version");
    expect(splitTitle({ by: "window" })).toBe("Split by the change");
    expect(originProblem(null)).toBe("No");
    expect(originProblem({ problem: "Yes" })).toBe("Yes");
  });
});
