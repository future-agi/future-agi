import { describe, expect, it } from "vitest";
import {
  RUN_TEMPLATES,
  briefOf,
  callIdsOf,
  reportBlockReason,
  reportDraft,
  scenarioKeysOf,
  templateOf,
  templateOfReport,
} from "../runInsightsModel";
import { MAX_REPORT_CALLS } from "src/api/simulate-environments/runReportLimits";

describe("run report templates", () => {
  it("map the four cards to Observe's lenses", () => {
    expect(RUN_TEMPLATES.map((t) => [t.title, t.lens])).toEqual([
      ["Where is the agent failing?", "failures"],
      ["What are callers asking for?", "usage"],
      ["How do conversations end?", "custom"],
      ["Ask your own question", "custom"],
    ]);
  });

  it("send the preset question for every template but your own", () => {
    expect(reportDraft({ templateId: "failures" })).toMatchObject({
      lens: "failures",
      question: "Where is the agent failing?",
      name: "Where is the agent failing?",
    });
    expect(
      reportDraft({ templateId: "endings", question: "ignored" }),
    ).toMatchObject({ lens: "custom", question: "How do conversations end?" });
    expect(
      reportDraft({ templateId: "custom", question: "  Why refunds fail?  " }),
    ).toMatchObject({
      lens: "custom",
      question: "Why refunds fail?",
      name: "Why refunds fail?",
    });
  });

  it("carry no unit, sample or calls: the server reads every finished call", () => {
    const draft = reportDraft({ templateId: "usage" });
    expect(draft).not.toHaveProperty("unit");
    expect(draft).not.toHaveProperty("sampleSize");
    expect(draft).not.toHaveProperty("scope");
  });

  it("tell a saved report's template by lens and question (round trip)", () => {
    RUN_TEMPLATES.filter((t) => t.id !== "custom").forEach((template) => {
      const draft = reportDraft({ templateId: template.id });
      expect(templateOfReport(draft).id).toBe(template.id);
    });
    expect(
      templateOfReport(reportDraft({ templateId: "custom", question: "Why?" }))
        .id,
    ).toBe("custom");
    expect(templateOfReport({ lens: "experience" }).id).toBe("custom");
  });

  it("fall back to the failures template for an unknown id", () => {
    expect(templateOf("nope").id).toBe("failures");
  });
});

describe("the trials a report reads", () => {
  const byId = new Map([
    ["c1", { id: "c1", status: "failed", sourceScenarioKey: "s-a" }],
    ["c2", { id: "c2", status: "failed", sourceScenarioKey: "s-a" }],
    ["c3", { id: "c3", status: "passed", sourceScenario: "Refund" }],
  ]);

  it("refuses rather than samples above the cap", () => {
    const base = { templateId: "failures" };
    expect(reportBlockReason({ ...base, calls: 54 })).toBeNull();
    expect(reportBlockReason({ ...base, calls: MAX_REPORT_CALLS + 1 })).toBe(
      `A report reads up to ${MAX_REPORT_CALLS} trials; this run has ${MAX_REPORT_CALLS + 1}.`,
    );
    expect(reportBlockReason({ ...base, calls: 12, maxCalls: 10 })).toMatch(
      "up to 10 trials; this run has 12",
    );
    expect(reportBlockReason({ ...base, calls: 0 })).toMatch(
      "no finished trials",
    );
  });

  it("waits for the server's count without a reason of its own", () => {
    expect(reportBlockReason({ templateId: "failures" })).toBeNull();
    expect(
      reportBlockReason({ templateId: "failures", calls: null }),
    ).toBeNull();
  });

  it("asks for your question before anything else", () => {
    expect(
      reportBlockReason({ templateId: "custom", question: " ", calls: 0 }),
    ).toBe("Type your question first.");
    expect(
      reportBlockReason({ templateId: "custom", question: "Why?", calls: 3 }),
    ).toBeNull();
  });

  it("finds a category's calls and their scenarios", () => {
    const units = [
      { unit_id: "c1", category_id: "cat-a" },
      { unit_id: "c2", category_id: "cat-b", sub_category_id: "sub-b1" },
      { unit_id: "c3", category_id: "cat-b" },
    ];
    expect(callIdsOf(units, ["cat-a"])).toEqual(["c1"]);
    expect(callIdsOf(units, ["sub-b1"])).toEqual(["c2"]);
    expect(callIdsOf(units, ["cat-a", "cat-b"])).toEqual(["c1", "c2", "c3"]);
    expect(scenarioKeysOf(["c1", "c2", "c3"], byId)).toEqual(["s-a", "Refund"]);
  });

  it("writes a finding as a brief without its citation numbers", () => {
    expect(
      briefOf({
        headline: "Skips the identity check in 5 trials #40, #12.",
        action: "Make the identity check a gate #3",
      }),
    ).toBe(
      "Skips the identity check in 5 trials. Make the identity check a gate",
    );
  });
});
