import { describe, expect, it } from "vitest";
import {
  inAppHref,
  namedProblem,
  originBack,
  originFromSeed,
  runBack,
  seedSplit,
  splitParam,
  splitSides,
  splitTitle,
  withHandedProblem,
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
      questions: [{ question: "Did this trace fail?" }],
      problem: "Yes",
    };
    expect(originFromSeed(seed, seed.questions)).toEqual({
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

  it("names the bad answer of the question it was handed over with only", () => {
    const question = "Did the user get “Cancel subscription” done?";
    const seed = {
      unit: "sessions",
      topic: { lens: "want", topicId: "t1", name: "Cancel subscription" },
      questions: [{ question, answerType: "yes_no" }],
      writtenFrom: "resolution",
      problem: "No",
    };
    const asked = { question: `${question} `, answerType: "yes_no" };
    const added = {
      question: "Did the agent hallucinate?",
      answerType: "yes_no",
    };
    expect(withHandedProblem(seed, [asked])).toEqual([
      { ...asked, problemAnswer: "No" },
    ]);
    expect(originFromSeed(seed, [asked])).toHaveProperty("problem", "No");
    // Beside another question it keeps it, and the run names it for its first.
    expect(withHandedProblem(seed, [asked, added])).toEqual([
      { ...asked, problemAnswer: "No" },
      added,
    ]);
    expect(originFromSeed(seed, [asked, added])).toHaveProperty(
      "problem",
      "No",
    );
    expect(originFromSeed(seed, [added, asked])).not.toHaveProperty("problem");
    // Reworded, or asked for categories, it is another question.
    expect(withHandedProblem(seed, [added])).toEqual([added]);
    expect(originFromSeed(seed, [added])).not.toHaveProperty("problem");
    const sorted = {
      ...asked,
      answerType: "category",
      categories: ["Done", "Left"],
    };
    expect(withHandedProblem(seed, [sorted])).toEqual([sorted]);
    expect(withHandedProblem(null, [asked])).toEqual([asked]);
  });

  // A hand-over that leads nowhere, checks nothing and splits nothing: the
  // run still says which answer is the bad one.
  it("keeps the bad answer alone when it is all the hand-over names", () => {
    const question = "Does this session show “Tool failed”?";
    const seed = {
      unit: "sessions",
      questions: [{ question, answerType: "yes_no" }],
      writtenFrom: "root_cause",
      problem: "Yes",
    };
    const origin = originFromSeed(seed, seed.questions);
    expect(origin).toEqual({ kind: "ask", problem: "Yes" });
    expect(originBack(origin)).toBeNull();
    const other = { question: "Was the customer polite?" };
    expect(originFromSeed(seed, [other])).toBeNull();

    // Asked beside another question too.
    expect(originFromSeed(seed, [...seed.questions, other])).toEqual(origin);

    const summary = { scope: { origin } };
    expect(namedProblem({ questions: [other], summary })).toBe("Yes");
    expect(namedProblem({ questions: [other, other], summary })).toBe("Yes");
    expect(namedProblem({ questions: [other], summary: null })).toBeNull();
  });

  it("reads the bad answer a question or an explanation names", () => {
    const [first, second] = ["Was it resolved?", "Did it repeat itself?"];
    const several = {
      questions: [
        { question: first, problemAnswer: "No" },
        { question: second, problemAnswer: "Yes" },
      ],
    };
    const asked = [{ question: first }, { question: second }];
    expect(
      withHandedProblem(several, asked).map((item) => item.problemAnswer),
    ).toEqual(["No", "Yes"]);
    const chip = { questions: [{ question: second }], bad: "Yes" };
    expect(withHandedProblem(chip, [{ question: second }])).toEqual([
      { question: second, problemAnswer: "Yes" },
    ]);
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

  it("names its sides", () => {
    const split = { by: "prompt_version", value: "v-24", label: "Prompt v2.4" };
    expect(splitSides(split, "sessions")).toEqual({
      with: "Prompt v2.4 sessions",
      without: "Earlier versions",
    });
    expect(splitTitle(split)).toBe("Split by prompt version");
    expect(splitTitle({ by: "window" })).toBe("Split by the change");
  });
});
