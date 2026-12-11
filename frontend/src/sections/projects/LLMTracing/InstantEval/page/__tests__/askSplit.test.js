import { describe, expect, it } from "vitest";
import { askSeed } from "src/sections/insights-hub/why/whyApi";
import {
  MODEL_EVENT,
  PROMPT_EVENT,
  explanation,
} from "src/sections/insights-hub/why/__tests__/whyFixtures";
import {
  askedSplitFor,
  readSplitParam,
  seedSplit,
  splitParam,
  splitRequest,
  splitWords,
} from "../askScope";

const VERSION = "3f1c9a52-0000-4000-8000-000000000024";
const ONSET = "2026-11-24T22:00:00.000Z";
// The suggestion for the change that leads; Yes is worse after a drop.
const CHIP = "Did replies change after Prompt v2.4?";

describe("the split a seed asks for", () => {
  it("splits by the prompt version that leads", () => {
    const split = seedSplit(askSeed(explanation(), "Why?"));
    expect(split).toEqual({
      by: "prompt_version",
      value: VERSION,
      label: "Prompt v2.4",
    });
    expect(splitWords(split)).toBe("split by prompt version");
  });

  it("splits by the model that leads", () => {
    const seed = askSeed(
      explanation({ result: { cause_event_id: MODEL_EVENT } }),
      "Why?",
    );
    const split = seedSplit(seed);
    expect(split).toEqual({
      by: "model",
      value: "claude-haiku-5-5",
      label: "claude-haiku-5-5",
    });
    expect(splitWords(split)).toBe("split by model");
  });

  it("splits before and after the onset when no version or model leads", () => {
    const seed = askSeed(
      explanation({ result: { cause_event_id: null } }),
      "Why?",
    );
    const split = seedSplit(seed);
    expect(split).toEqual({ by: "window", at: ONSET, label: "Nov 24" });
    expect(splitWords(split)).toBe("split at Nov 24");
  });

  it("asks for no split without a version, a model or an onset", () => {
    const quiet = explanation({
      result: { cause_event_id: null, change: { is_noise: true } },
    });
    expect(seedSplit(askSeed(quiet, "Why?"))).toBeNull();
    // Every other hand-off.
    expect(seedSplit({ unit: "sessions", label: "Past 7D" })).toBeNull();
    expect(seedSplit(null)).toBeNull();
    expect(splitWords(null)).toBe("");
  });

  it("keeps the bad answer when the seed names one", () => {
    const seed = askSeed(explanation(), "Why?");
    expect(seedSplit({ ...seed, split: { ...seed.split, bad: "Yes" } })).toEqual(
      { by: "prompt_version", value: VERSION, label: "Prompt v2.4", bad: "Yes" },
    );
  });

  it("keeps the bad answer a suggested question names", () => {
    const seed = askSeed(explanation(), CHIP);
    expect(seedSplit(seed)).toEqual({
      by: "prompt_version",
      value: VERSION,
      label: "Prompt v2.4",
      bad: "Yes",
    });
    // A tool change leads: split at the onset, with the same bad answer.
    const toolLeads = explanation({
      result: {
        events: explanation().result.events.map((event) =>
          event.id === PROMPT_EVENT ? { ...event, kind: "tool" } : event,
        ),
      },
    });
    expect(seedSplit(askSeed(toolLeads, CHIP))).toEqual({
      by: "window",
      at: ONSET,
      label: "Nov 24",
      bad: "Yes",
    });
  });
});

describe("the split a run from the composer keeps", () => {
  const seed = askSeed(explanation(), CHIP);
  const split = seedSplit(seed);

  it("keeps the bad answer while the seed's question is asked", () => {
    expect(askedSplitFor(split, seed, [{ question: ` ${CHIP} ` }])).toEqual(
      split,
    );
  });

  it("drops it for an edited question, or more than one", () => {
    const { bad, ...plain } = split;
    expect(bad).toBe("Yes");
    expect(askedSplitFor(split, seed, [{ question: "Other?" }])).toEqual(plain);
    expect(
      askedSplitFor(split, seed, [{ question: CHIP }, { question: "Other?" }]),
    ).toEqual(plain);
  });

  it("passes a split without a bad answer through", () => {
    expect(askedSplitFor(null, seed, [])).toBeNull();
    const window = { by: "window", at: ONSET, label: "Nov 24" };
    expect(askedSplitFor(window, seed, [])).toBe(window);
  });
});

describe("the split in a run's link", () => {
  it("round-trips through the link", () => {
    const split = { by: "model", value: "gpt-4o", label: "gpt-4o", bad: "No" };
    expect(readSplitParam(splitParam(split))).toEqual(split);
    const window = { by: "window", at: ONSET, label: "Nov 24" };
    expect(readSplitParam(splitParam(window))).toEqual(window);
  });

  it("reads nothing it can't use", () => {
    expect(readSplitParam(null)).toBeNull();
    expect(readSplitParam("")).toBeNull();
    expect(readSplitParam("not json")).toBeNull();
    expect(readSplitParam("[]")).toBeNull();
    expect(readSplitParam(JSON.stringify({ by: "tool", value: "x" }))).toBeNull();
    expect(readSplitParam(JSON.stringify({ by: "model" }))).toBeNull();
    expect(
      readSplitParam(JSON.stringify({ by: "window", at: "yesterday" })),
    ).toBeNull();
    expect(
      readSplitParam(JSON.stringify({ by: "model", value: "m".repeat(256) })),
    ).toBeNull();
  });

  it("names the model as the first side when the link has no label", () => {
    expect(readSplitParam(JSON.stringify({ by: "model", value: "m" }))).toEqual(
      { by: "model", value: "m", label: "m" },
    );
  });
});

describe("the summary's split parameter", () => {
  it("sends only what the server reads", () => {
    expect(
      JSON.parse(
        splitRequest({
          by: "prompt_version",
          value: VERSION,
          label: "Prompt v2.4",
          bad: "Yes",
        }),
      ),
    ).toEqual({ by: "prompt_version", value: VERSION });
    expect(
      JSON.parse(splitRequest({ by: "window", at: ONSET, label: "Nov 24" })),
    ).toEqual({ by: "window", at: ONSET });
    expect(splitRequest(null)).toBeNull();
  });
});
