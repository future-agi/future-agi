import { describe, expect, it } from "vitest";
import {
  bySeverity,
  checksText,
  citationBudget,
  distinctHighlights,
  highlightTitle,
  normalizeFindings,
  refsInText,
  shortTitle,
  splitFirstSentence,
  verificationNote,
} from "../insightsFindings";

// The hub's highlight cards: six-word titles, each quote once.
describe("hub highlights", () => {
  it("cuts a title to six words, marking the cut", () => {
    expect(shortTitle("Asked for a refund, got none")).toBe(
      "Asked for a refund, got none",
    );
    expect(
      shortTitle("The agent said the refund was done while the tool said no"),
    ).toBe("The agent said the refund was…");
    expect(shortTitle("One, two, three, four, five, six, seven")).toBe(
      "One, two, three, four, five, six…",
    );
  });

  it("shows a quote repeated word for word once", () => {
    const same = { title: "Late parcel", quote: "Where is my order?" };
    const again = { title: "Still late", quote: " where is  my order? " };
    const other = { title: "Refund", quote: "I want my money back" };
    const untitled = { summary: "No quote here." };
    expect(
      distinctHighlights([same, again, other, untitled], (h) => h.quote),
    ).toEqual([same, other, untitled]);
  });
});
import runFixture from "./fixtures/run_sessions_failures.json";
import enrichedFixture from "./fixtures/run_sessions_failures_enriched.json";
import omegaFixture from "./fixtures/run_sessions_failures_omega.json";

const legacy = runFixture.result.result.summary;
const enriched = enrichedFixture.result.result.summary;
const omega = omegaFixture.result.result.summary;

// `result.engine` of a run on the Insights agent's v1 and v2 contracts.
const V1 = { kind: "omega", contract: "insights-agent/v1" };
const V2 = { kind: "omega", contract: "insights-agent/v2" };

// What the v2 writer stores when its verifier failed: no finding shown, the
// findings kept apart under `unverified` (ee/agenthub/insights/report.py).
const failedV2 = {
  title: "Where does the agent fall short?",
  findings: [],
  key_points: [],
  highlights: [],
  examples: [],
  dropped_points: 0,
  verification: {
    status: "failed",
    reason: "verifier_failed",
    numbers: true,
    quotes: false,
    audit: false,
  },
  unverified: {
    findings: [
      { headline: "Refunds stall at lookup.", severity: "medium", refs: [] },
      { headline: "Second finding", severity: "medium", refs: [] },
    ],
    category_insights: {},
    status: "failed",
    reason: "verifier_failed",
  },
  status: "unverified",
};

describe("splitFirstSentence", () => {
  it("splits at the first sentence end", () => {
    expect(
      splitFirstSentence("Harbor loops on lookups. Add a handoff (#3)."),
    ).toEqual({
      headline: "Harbor loops on lookups.",
      rest: "Add a handoff (#3).",
    });
  });

  it("does not split inside decimals, citations or abbreviations", () => {
    expect(
      splitFirstSentence(
        "8 conversations had a median latency of 11.7s, e.g. during outages (#5, #6). Give a fallback.",
      ),
    ).toEqual({
      headline:
        "8 conversations had a median latency of 11.7s, e.g. during outages (#5, #6).",
      rest: "Give a fallback.",
    });
  });

  it("keeps a closing bracket or quote with the headline", () => {
    expect(
      splitFirstSentence('It said "check back later." Then it stopped.'),
    ).toEqual({
      headline: 'It said "check back later."',
      rest: "Then it stopped.",
    });
  });

  it("returns the whole text when there is one sentence", () => {
    expect(splitFirstSentence("  One sentence only  ")).toEqual({
      headline: "One sentence only",
      rest: "",
    });
    expect(splitFirstSentence("")).toEqual({ headline: "", rest: "" });
  });
});

describe("normalizeFindings", () => {
  it("reads the engine's findings with severity, action and refs", () => {
    const findings = normalizeFindings(enriched);
    expect(findings).toHaveLength(5);
    expect(findings[0]).toMatchObject({
      severity: "high",
      action:
        "Add a handoff after two failed lookups or one explicit request for a human.",
      categoryIds: ["3ffe0720fc9b"],
      legacy: false,
    });
    // #11 is written in the detail; #3 is only in refs, so it trails.
    expect(findings[0].trailingRefs).toEqual([3]);
    expect(findings[0].evidence[0].quote).toBe(
      "no. a human. agent. representative",
    );
    expect(findings[4].severity).toBe("low");
  });

  it("turns legacy key points into findings: first sentence bold, rest detail", () => {
    const findings = normalizeFindings(legacy);
    expect(findings).toHaveLength(5);
    expect(findings[0].headline).toBe(
      "Unresponsive support is the most damaging failure: 26 conversations (36%) from 15 users, all ended unresolved or abandoned and all with negative sentiment (1.5 average).",
    );
    expect(findings[0].detail).toMatch(/^Harbor loops and never escalates/);
    expect(findings[0]).toMatchObject({
      severity: null,
      action: "",
      legacy: true,
      categoryIds: ["3ffe0720fc9b"],
    });
    // Both refs are written in the text, so none trail.
    expect(findings[0].trailingRefs).toEqual([]);
  });

  it("falls back to key points when findings is empty, and is empty for a failed summary", () => {
    expect(normalizeFindings({ ...legacy, findings: [] })).toHaveLength(5);
    expect(normalizeFindings({ error: "unavailable" })).toEqual([]);
    expect(normalizeFindings(undefined)).toEqual([]);
  });

  it("drops a severity it does not know", () => {
    const [finding] = normalizeFindings({
      findings: [{ headline: "x", severity: "critical" }],
    });
    expect(finding.severity).toBeNull();
  });
});

describe("refsInText", () => {
  it("collects every cited number", () => {
    expect([...refsInText("a (#1, #2)", "b #7", undefined)]).toEqual([1, 2, 7]);
  });
});

describe("verificationNote", () => {
  it("counts findings and what was dropped", () => {
    expect(verificationNote(enriched, 5)).toEqual({
      checked: true,
      verifier: false,
      text: "5 findings checked against the report's statistics and the cited examples · 1 dropped",
    });
    expect(verificationNote(legacy, 5).text).toBe(
      "5 findings checked against the report's statistics",
    );
    expect(verificationNote({ ...enriched, verified: false }, 5).checked).toBe(
      false,
    );
  });

  it("names only the checks that ran", () => {
    // The built-in engine checks numbers against the statistics, not the
    // examples its findings cite.
    const builtIn = {
      ...enriched,
      findings: enriched.findings.map((f) => ({ ...f, evidence: [] })),
      verification: { numbers: true, quotes: false, audit: false },
    };
    expect(verificationNote(builtIn, 5)).toEqual({
      checked: true,
      verifier: false,
      text: "5 findings checked against the report's statistics · 1 dropped",
    });
    // What the summary says ran wins over whether quotes are shown.
    expect(
      verificationNote(
        { ...enriched, verification: { numbers: true, quotes: false } },
        5,
      ).text,
    ).toBe("5 findings checked against the report's statistics · 1 dropped");
    expect(
      verificationNote(
        { ...builtIn, verification: { numbers: true, quotes: true } },
        5,
      ).text,
    ).toBe(
      "5 findings checked against the report's statistics and the cited examples · 1 dropped",
    );
    // A run from before the summary said so: no quotes, no examples checked.
    const { verification: _ignored, ...older } = builtIn;
    expect(verificationNote(older, 5).text).toBe(
      "5 findings checked against the report's statistics · 1 dropped",
    );
  });
});

describe("real Omega summaries", () => {
  it("reads every finding with its quotes", () => {
    const findings = normalizeFindings(omega);
    expect(findings).toHaveLength(6);
    expect(findings[0]).toMatchObject({
      severity: "high",
      legacy: false,
      categoryIds: ["b98de668aa5f"],
    });
    expect(findings[0].refs.map((r) => r.ref)).toEqual([1, 2, 3]);
    expect(findings[0].evidence[0].quote).toBe(
      "Apologies for the confusion! Could you please provide your order number?",
    );
  });

  it("says when an independent verifier passed the findings", () => {
    expect(verificationNote(omega, 6)).toEqual({
      checked: true,
      verifier: true,
      text: "6 findings checked by an independent verifier against the statistics and cited examples",
    });
  });

  it("flags a verifier that did not pass, and failed investigations", () => {
    const failed = verificationNote(
      { ...omega, verification: { model_verifier: "failed" } },
      6,
    );
    expect(failed.checked).toBe(false);
    expect(
      verificationNote(
        {
          ...omega,
          verification: {
            model_verifier: "passed",
            investigations_failed: 2,
            request_evidence_discarded: 1,
          },
        },
        6,
      ).text,
    ).toMatch(/· 1 dropped · 2 could not be investigated$/);
  });
});

describe("checksText", () => {
  it("says how many findings were checked and dropped", () => {
    expect(checksText(legacy)).toBe("5 findings checked · 0 dropped");
    expect(checksText(enriched)).toBe("5 findings checked · 1 dropped");
  });

  it("says verified only when the independent verifier passed them", () => {
    expect(checksText(omega)).toBe("6 findings verified · 0 dropped");
    expect(
      checksText({ ...omega, verification: { model_verifier: "failed" } }),
    ).toBe("6 findings not confirmed · 0 dropped");
    expect(
      checksText({
        ...omega,
        verification: {
          model_verifier: "passed",
          investigations_failed: 2,
          request_evidence_discarded: 1,
        },
      }),
    ).toBe("6 findings verified · 1 dropped · 2 could not be investigated");
  });

  it("reads a v2 run's verifier status before the older verdict", () => {
    expect(
      checksText(
        {
          ...omega,
          verification: { status: "verified", numbers: true, quotes: true },
        },
        V2,
      ),
    ).toBe("6 findings verified · 0 dropped");
    // Some claims went unjudged: checked, not verified.
    expect(
      checksText(
        {
          ...omega,
          verification: { status: "incomplete", model_verifier: "passed" },
        },
        V2,
      ),
    ).toBe("6 findings checked · 0 dropped");
  });

  it("reads the verdict where the report's engine records it when the fields disagree", () => {
    const passedByStatus = {
      ...omega,
      verification: { status: "verified", model_verifier: "failed" },
    };
    const failedByStatus = {
      ...omega,
      verification: { status: "failed", model_verifier: "passed" },
    };
    // A v1 report, or one with no engine contract: its model_verifier.
    [V1, undefined].forEach((engine) => {
      expect(checksText(passedByStatus, engine)).toBe(
        "6 findings not confirmed · 0 dropped",
      );
      expect(verificationNote(passedByStatus, 6, engine).checked).toBe(false);
      expect(checksText(failedByStatus, engine)).toBe(
        "6 findings verified · 0 dropped",
      );
      expect(verificationNote(failedByStatus, 6, engine)).toMatchObject({
        checked: true,
        verifier: true,
      });
    });
    // A v2 report: its status.
    expect(checksText(passedByStatus, V2)).toBe(
      "6 findings verified · 0 dropped",
    );
    expect(verificationNote(passedByStatus, 6, V2)).toMatchObject({
      checked: true,
      verifier: true,
    });
    // A failed v2 verdict keeps every finding apart, as the writer stores it.
    const failedDespiteVerifier = {
      ...failedV2,
      verification: { ...failedV2.verification, model_verifier: "passed" },
    };
    expect(checksText(failedDespiteVerifier, V2)).toBe(
      "0 findings retained · 2 not confirmed · 0 dropped",
    );
    // The note's own contract, for findings that are shown.
    expect(verificationNote(failedByStatus, 6, V2).checked).toBe(false);
  });

  it("keeps a failed v2 verdict when every finding was kept apart", () => {
    // Nothing shown, so nothing retained; the two kept apart are named.
    expect(checksText(failedV2, V2)).toBe(
      "0 findings retained · 2 not confirmed · 0 dropped",
    );
    expect(checksText({ ...failedV2, unverified: { findings: [] } }, V2)).toBe(
      "0 findings retained · not confirmed · 0 dropped",
    );
  });

  it("says what was dropped when the checks left no finding", () => {
    expect(
      checksText({
        findings: [],
        key_points: [],
        dropped_points: 3,
        verification: { numbers: true, quotes: false },
      }),
    ).toBe("0 findings retained · 3 dropped");
    expect(
      checksText({
        findings: [],
        key_points: [],
        dropped_points: 0,
        verification: { investigations_failed: 2 },
      }),
    ).toBe("0 findings retained · 0 dropped · 2 could not be investigated");
  });

  it("tells what could not be checked apart from what was dropped", () => {
    const left = (findings, highlights) => ({
      ...legacy,
      checks: { status: "incomplete", unchecked: { findings, highlights } },
    });
    expect(checksText(left(4, 2))).toBe(
      "5 findings checked · 0 dropped · 4 findings and 2 highlights could not be checked in full",
    );
    expect(checksText(left(1, 0))).toMatch(
      /· 0 dropped · 1 finding could not be checked in full$/,
    );
    expect(checksText(left(0, 1))).toMatch(
      /· 1 highlight could not be checked in full$/,
    );
    expect(checksText(left(0, 0))).toBe("5 findings checked · 0 dropped");
    expect(verificationNote(left(4, 2), 5)).toMatchObject({
      checked: true,
      text: "5 findings checked against the report's statistics · 4 findings and 2 highlights could not be checked in full",
    });
  });

  it("is empty when there are no findings and nothing was dropped", () => {
    expect(checksText({ error: "unavailable" })).toBeNull();
    expect(checksText(undefined)).toBeNull();
    expect(
      checksText({ findings: [], key_points: [], dropped_points: 0 }),
    ).toBeNull();
    expect(
      checksText({ findings: [], key_points: [], dropped_points: 0 }, V2),
    ).toBeNull();
  });
});

describe("bySeverity", () => {
  it("puts high first, then medium, low and none, keeping ties in order", () => {
    const findings = [
      { headline: "a", severity: "low" },
      { headline: "b", severity: null },
      { headline: "c", severity: "high" },
      { headline: "d", severity: "medium" },
      { headline: "e", severity: "high" },
    ];
    expect(bySeverity(findings).map((f) => f.headline)).toEqual([
      "c",
      "e",
      "d",
      "a",
      "b",
    ]);
    // The input is not reordered in place.
    expect(findings[0].headline).toBe("a");
  });
});

describe("highlightTitle", () => {
  it("uses the title, else the summary's first sentence, cut at a word", () => {
    expect(highlightTitle({ title: "Short title" })).toBe("Short title");
    expect(
      highlightTitle({
        summary:
          "The customer repeatedly asked to speak to a human and rejected the bot's replies, then gave up without getting help. More.",
      }),
    ).toBe(
      "The customer repeatedly asked to speak to a human and rejected the bot's replies, then…",
    );
    expect(highlightTitle({ title: "x".repeat(120) })).toHaveLength(90);
  });
});

describe("citationBudget", () => {
  it("keeps the first four citations in reading order and folds the rest", () => {
    const finding = {
      headline: "Policy fails (#12, #13)",
      detail: "Refunds after threats (#14, #15, #16) and codes #17.",
      trailingRefs: [18],
      action: "Enforce it (#12).",
    };
    expect(citationBudget(finding)).toEqual({
      hidden: new Set([16, 17, 18]),
      more: [16, 17, 18],
      at: "detail",
    });
  });

  it("folds trailing refs after the text and ignores unknown numbers", () => {
    const finding = {
      headline: "Order #12345 lost (#1)",
      detail: "Seen in #2 and #3.",
      trailingRefs: [4, 5],
      action: "",
    };
    const known = (n) => n < 100;
    expect(citationBudget(finding, known)).toEqual({
      hidden: new Set([5]),
      more: [5],
      at: "trailing",
    });
  });

  it("hides nothing at four or fewer", () => {
    expect(
      citationBudget({ headline: "#1 #2", detail: "#3", trailingRefs: [4] })
        .more,
    ).toEqual([]);
  });
});
