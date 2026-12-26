import { describe, expect, it } from "vitest";
import {
  agoText,
  agreementText,
  answerName,
  answerSentence,
  changeCell,
  changeSentence,
  compareText,
  crossedAnswers,
  giversText,
  headline,
  itemsText,
  lengthText,
  matchesByChance,
  number,
  percent,
  worstAnswer,
} from "../scoreText";
import {
  BEFORE,
  items,
  label,
  overviewRow,
  starReport,
  thumbsReport,
} from "./fixtures";

// Every sentence for each kind of score, and for none, one and very many.

const withScale = (report) => ({ ...report, scale: report.details.scale });
const say = (report) => answerSentence(withScale(report));

describe("numbers", () => {
  it("never rounds something to nothing nor most to all", () => {
    expect(percent(0)).toBe("0%");
    expect(percent(0.001)).toBe("under 1%");
    expect(percent(0.761)).toBe("76%");
    expect(percent(0.999)).toBe("over 99%");
    expect(percent(1)).toBe("100%");
    expect(percent(null)).toBe("—");
  });

  it("shows an answer as finely as its scale needs", () => {
    expect(number(3.8421, "star")).toBe("3.8");
    expect(number(0.2188, "numeric", { min: 0, max: 1 })).toBe("0.22");
    expect(number(77.19, "numeric", { min: 0, max: 100 })).toBe("77.2");
    expect(number(4210.4, "numeric", { min: 0, max: 9000 })).toBe("4,210");
    expect(number(-0.0001, "numeric", { min: 0, max: 1 })).toBe("0");
    expect(number(null)).toBe("—");
  });

  it("names a range by its length", () => {
    const from = "2026-11-01T00:00:00Z";
    expect(lengthText({ start: from, end: "2026-12-01T00:00:00Z" })).toBe(
      "30 days",
    );
    // The seven days of a preset start on the hour, a little early.
    expect(lengthText({ start: from, end: "2026-11-08T07:00:00Z" })).toBe(
      "7 days",
    );
    expect(lengthText({ start: from, end: "2026-11-02T00:00:00Z" })).toBe(
      "day",
    );
    expect(lengthText({ start: from, end: "2026-11-01T06:00:00Z" })).toBe(
      "6 hours",
    );
  });

  it("says how long ago in one short word", () => {
    const now = Date.parse("2026-12-26T12:00:00Z");
    expect(agoText("2026-12-26T11:59:40Z", now)).toBe("just now");
    expect(agoText("2026-12-26T11:48:00Z", now)).toBe("12 min ago");
    expect(agoText("2026-12-26T01:00:00Z", now)).toBe("11 h ago");
    expect(agoText("2026-12-20T12:00:00Z", now)).toBe("6 d ago");
    expect(agoText("2026-10-03T12:00:00Z", now)).toBe("3 Oct");
    expect(agoText("2025-10-03T12:00:00Z", now)).toBe("3 Oct 2025");
  });
});

describe("the row of a score", () => {
  it("reads the number people read first", () => {
    expect(
      headline(overviewRow("t", { headline: { value: 0.76, category: "up" } })),
    ).toEqual({ figure: "76%", rest: "thumbs up" });
    expect(
      headline(
        overviewRow("s", {
          kind: "numeric",
          headline: { value: 3.84, category: null },
          scale: { min: 1, max: 5 },
        }),
      ),
    ).toEqual({ figure: "3.8", rest: "of 5 stars" });
    expect(
      headline(
        overviewRow("c", { headline: { value: 0.61, category: "Correct" } }),
      ),
    ).toEqual({ figure: "61%", rest: "Correct" });
    expect(
      headline(
        overviewRow("a", {
          kind: "numeric",
          headline: { value: 72, category: null },
          scale: { min: 0, max: 100 },
        }),
      ),
    ).toEqual({ figure: "72", rest: "on average, 0 to 100" });
    expect(
      headline(overviewRow("w", { kind: "text", latest: "Too long" })).quote,
    ).toBe("Too long");
  });

  const against = { beforeWindow: BEFORE };
  const thumbs = (change, rest) =>
    overviewRow("t", {
      headline: { value: 0.76, category: "up" },
      before: { n: 380, value: 0.68 },
      change,
      ...rest,
    });

  it("colours only a change that chance would not explain", () => {
    const up = changeCell(
      thumbs({ delta: 0.08, clear: true, better: true }),
      against,
    );
    expect(up).toMatchObject({ text: "8 points up", tone: "good" });
    expect(up.hint).toBe(
      "The 30 days before: 68% of 380 answers. More than chance would explain.",
    );
    expect(
      changeCell(thumbs({ delta: -0.01, clear: true, better: false }), against),
    ).toMatchObject({ text: "1 point down", tone: "bad" });
    const unclear = changeCell(
      thumbs({ delta: 0.08, clear: false, better: null }),
      against,
    );
    expect(unclear).toMatchObject({ text: "no clear change", tone: "quiet" });
    expect(unclear.hint).toMatch(/could be chance/);
  });

  it("takes no side where a score does not say which way is good", () => {
    const risk = overviewRow("a", {
      kind: "numeric",
      scale: { min: 0, max: 100 },
      headline: { value: 77, category: null },
      before: { n: 1, value: 71 },
      change: { delta: 6.25, clear: true, better: null },
    });
    expect(changeCell(risk, against)).toMatchObject({
      text: "6.3 up",
      tone: "known",
    });
    expect(changeCell(risk, against).hint).toMatch(/71 from 1 answer\./);
  });

  it("does not call a change what the page would show as none", () => {
    expect(
      changeCell(thumbs({ delta: 0.002, clear: true, better: true }), against),
    ).toMatchObject({ text: "no clear change", tone: "quiet" });
  });

  it("says why there is nothing to compare", () => {
    expect(changeCell(thumbs(null, { before: null }), against)).toMatchObject({
      text: "nothing before",
      hint: "Nobody gave this score in the 30 days before.",
    });
    expect(
      changeCell(thumbs(null), { ...against, beforeCounted: false }).text,
    ).toBe("not compared");
    expect(
      changeCell(
        overviewRow("w", { kind: "text", before: { n: 12, value: null } }),
        against,
      ).text,
    ).toBe("12 before");
  });

  it("names who gave it", () => {
    expect(
      giversText({
        people: 5,
        sources: [
          { score_source: "api", n: 9 },
          { score_source: "human", n: 5 },
          { score_source: "end_user", n: 2 },
        ],
      }),
    ).toEqual(["5 people", "end users", "API"]);
    expect(
      giversText(
        {
          people: 0,
          sources: [
            { score_source: "imported", n: 1 },
            { score_source: "api", n: 1 },
            { score_source: "auto", n: 1 },
          ],
        },
        true,
      ),
    ).toEqual(["the API", "automation", "an import"]);
    expect(
      giversText({ people: 1, sources: [{ score_source: "human", n: 1 }] }),
    ).toEqual(["1 person"]);
    // Every person who scored has left: the scores stay.
    expect(
      giversText({ people: 0, sources: [{ score_source: "human", n: 1 }] }),
    ).toEqual(["people"]);
  });
});

describe("the answer of one score", () => {
  it("is a sentence for each kind", () => {
    expect(say(thumbsReport())).toBe("75% thumbs up, from 4 answers");
    expect(say(starReport([1, 0, 2, 4, 3]))).toBe(
      "3.8 of 5 stars on average, from 10 ratings",
    );
    expect(
      say(
        thumbsReport({
          distribution: {
            label: label("a"),
            kind: "numeric",
            n: 1208,
            mean: 72.4,
            categories: [],
          },
          details: {
            headline: { value: 72.4, category: null },
            scale: { min: 0, max: 100 },
          },
        }),
      ),
    ).toBe("72.4 on average on a scale of 0 to 100, from 1,208 scores");
    expect(
      say(
        thumbsReport({
          distribution: {
            label: label("c"),
            n: 240,
            categories: [
              { value: "Correct", count: 146 },
              { value: "Wrong", count: 94 },
            ],
          },
          details: { headline: { value: 146 / 240, category: "Correct" } },
        }),
      ),
    ).toBe("“Correct” was given most: in 61% of 240 answers");
    expect(
      say(
        thumbsReport({
          distribution: { label: label("w"), kind: "text", n: 38 },
        }),
      ),
    ).toBe("38 written answers");
  });

  it("does not average or share out a single answer", () => {
    const one = (category) => ({
      distribution: {
        n: 1,
        categories: [
          { value: "up", count: category === "up" ? 1 : 0 },
          { value: "down", count: category === "down" ? 1 : 0 },
        ],
      },
      details: {
        headline: { value: category === "up" ? 1 : 0, category: "up" },
      },
    });
    expect(say(thumbsReport(one("down")))).toBe("1 answer: thumbs down");
    expect(say(thumbsReport(one("up")))).toBe("1 answer: thumbs up");
    expect(say(starReport([0, 0, 0, 1, 0]))).toBe("1 rating: 4 of 5 stars");
    expect(
      say(
        thumbsReport({
          distribution: { label: label("w"), kind: "text", n: 1 },
        }),
      ),
    ).toBe("1 written answer");
  });

  it("names no leader where answers are level", () => {
    const level = (count) =>
      say(
        thumbsReport({
          distribution: {
            label: label("c"),
            n: count * 2,
            categories: [
              { value: "Correct", count },
              { value: "Wrong", count },
            ],
          },
          details: { headline: { value: 0.5, category: "Correct" } },
        }),
      );
    expect(level(12)).toBe(
      "No answer leads: “Correct” and “Wrong” were given 12 times each",
    );
    expect(level(1)).toBe(
      "No answer leads: “Correct” and “Wrong” were given 1 time each",
    );
  });

  it("sets it against the period before", () => {
    const change = (delta, clear, before = { n: 380, value: 0.68 }) =>
      changeSentence(
        withScale(
          thumbsReport({
            details: { before, change: { delta, clear, better: null } },
          }),
        ),
      );
    expect(change(0.08, true)).toBe(
      "That is 8 points higher than in the 30 days before (68% of 380).",
    );
    expect(change(-0.08, true)).toBe(
      "That is 8 points lower than in the 30 days before (68% of 380).",
    );
    expect(change(0.05, false)).toBe(
      "In the 30 days before it was 68% of 380; the difference could be chance.",
    );
    expect(change(0.001, false)).toBe(
      "The same as in the 30 days before (68% of 380).",
    );
    expect(
      changeSentence(withScale(thumbsReport({ details: { before: null } }))),
    ).toBe("Nobody gave this score in the 30 days before.");
    expect(
      changeSentence(
        withScale(
          thumbsReport({ details: { before: null, before_too_many: true } }),
        ),
      ),
    ).toBe("The 30 days before hold too many scores to compare with.");
    expect(
      changeSentence(
        withScale(
          starReport([1, 1, 1, 1, 1], {
            details: {
              before: { n: 229, value: 3.5 },
              change: { delta: -0.31, clear: true, better: false },
            },
          }),
        ),
      ),
    ).toBe(
      "That is 0.3 stars lower than in the 30 days before (3.5, from 229).",
    );
  });

  it("points to the answers most worth opening", () => {
    expect(worstAnswer(thumbsReport())).toEqual({
      index: 1,
      count: 1,
      text: "1 answer was thumbs down, on",
    });
    expect(worstAnswer(starReport([0, 14, 2, 1, 1]))).toMatchObject({
      index: 1,
      text: "The lowest, 2 stars, was given 14 times, on",
    });
    expect(worstAnswer(starReport([1, 0, 0, 0, 1])).text).toBe(
      "The lowest, 1 star, was given once, on",
    );
    // Only five stars: nothing is low.
    expect(worstAnswer(starReport([0, 0, 0, 0, 6]))).toBeNull();
    // Nobody pressed down, or the score takes no side.
    expect(
      worstAnswer(
        thumbsReport({
          distribution: {
            categories: [
              { value: "up", count: 4 },
              { value: "down", count: 0 },
            ],
          },
        }),
      ),
    ).toBeNull();
    expect(
      worstAnswer(thumbsReport({ distribution: { label: label("c") } })),
    ).toBeNull();
  });

  it("counts what was scored in words", () => {
    expect(itemsText(items(1904, 312, 96))).toBe(
      "1,904 traces, 312 spans and 96 sessions",
    );
    expect(itemsText(items(1))).toBe("1 trace");
    expect(itemsText(items(0, 1, 2))).toBe("1 span and 2 sessions");
  });

  it("names a given answer", () => {
    expect(
      answerName("thumbs_up_down", { value: null, values: ["down"] }),
    ).toBe("Thumbs down");
    expect(answerName("star", { value: 1, values: [] })).toBe("1 star");
    expect(answerName("star", { value: 4, values: [] })).toBe("4 stars");
    expect(
      answerName("categorical", { value: null, values: ["Long", "Rude"] }),
    ).toBe("Long, Rude");
  });
});

describe("whether they agree", () => {
  const reviewers = (rest) => ({
    n: 100,
    items: items(100),
    min_overlap: 5,
    agreed: 82,
    expected: 50.2,
    alpha: 0.64,
    typical_gap: null,
    random_gap: null,
    differ: 18,
    differences: [],
    ...rest,
  });
  const thumbs = { label: label("t"), kind: "categorical" };
  const stars = { label: label("s"), kind: "numeric" };

  it("says it in counts, against chance, and names the measure in the hint", () => {
    const { verdict, text, hint } = agreementText(reviewers(), thumbs);
    expect(`${verdict} ${text}`).toBe(
      "They mostly agree. Two or more people scored the same 100 traces and gave the same answer on 82. By chance it would be about 50.",
    );
    expect(hint).toMatch(/^Krippendorff's alpha 0\.64/);
    expect(text).not.toMatch(/alpha|kappa|Krippendorff/i);
  });

  it.each([
    [0.9, "They nearly always agree."],
    [0.45, "They often differ."],
    [0.2, "They agree little more than by chance."],
    [0, "They agree no more than by chance."],
    [-0.4, "They agree no more than by chance."],
  ])("reads an alpha of %s", (alpha, verdict) => {
    expect(agreementText(reviewers({ alpha }), thumbs).verdict).toBe(verdict);
  });

  it("measures numbers by how far they are apart", () => {
    const { text } = agreementText(
      reviewers({ typical_gap: 0.62, random_gap: 1.3, agreed: 41 }),
      stars,
      { min: 1, max: 5 },
    );
    expect(text).toBe(
      "Two or more people scored the same 100 traces and gave the same stars on 41. Their answers are 0.6 stars apart on average; two picked at random would be 1.3 stars apart.",
    );
  });

  it("claims nothing from nothing, little or one kind of answer", () => {
    expect(
      agreementText(reviewers({ n: 0, items: items(), agreed: 0 }), thumbs)
        .text,
    ).toBe("Nothing here was scored by two people, so there is no telling.");
    expect(
      agreementText(
        reviewers({ n: 1, items: items(1), agreed: 0, alpha: 0 }),
        thumbs,
      ),
    ).toEqual({
      verdict: "",
      text: "Two or more people scored the same trace: too few to say whether they agree.",
      hint: "",
    });
    expect(
      agreementText(
        reviewers({ n: 12, items: items(12), agreed: 12, alpha: null }),
        thumbs,
      ),
    ).toMatchObject({
      verdict: "They all agree.",
      text: "Two or more people scored the same 12 traces, and gave the same answer each time.",
    });
  });

  it("does not call spans and sessions traces", () => {
    expect(
      agreementText(reviewers({ items: items(0, 0, 100) }), thumbs).text,
    ).toMatch(/the same 100 sessions/);
    expect(
      agreementText(reviewers({ items: items(60, 40) }), thumbs).text,
    ).toMatch(/the same 100 items/);
  });
});

describe("two scores set against each other", () => {
  it("finds how often they would match by chance", () => {
    // 5 of 10 each way: half of the ten would match by chance.
    expect(
      matchesByChance([
        [4, 1],
        [1, 4],
      ]),
    ).toBeCloseTo(5);
    expect(matchesByChance([[7]])).toBeCloseTo(7);
  });

  it("says what two sets of answers have in common", () => {
    const { text, hint } = compareText(
      {
        label: label("c"),
        kind: "categorical",
        n: 10,
        kappa: 0.6,
        labels: ["fail", "pass"],
        matrix: [
          [4, 1],
          [1, 4],
        ],
      },
      "Judge",
    );
    expect(text).toBe(
      "10 have both scores, and the two say the same on 8. By chance it would be about 5.",
    );
    expect(hint).toMatch(/^Cohen's kappa 0\.60/);
  });

  it("does not look for agreement where two scores share no answer", () => {
    const agreement = {
      label: label("c"),
      kind: "categorical",
      n: 13,
      kappa: 0,
      labels: ["Correct", "Too long", "Wrong"],
      matrix: [
        [0, 0, 0],
        [5, 0, 8],
        [0, 0, 0],
      ],
    };
    expect(crossedAnswers(agreement)).toEqual({
      rows: ["Too long"],
      columns: ["Correct", "Wrong"],
    });
    expect(compareText(agreement, "Problems")).toEqual({
      text: "13 have both scores. The two use different answers: the table shows which go together.",
      hint: "",
    });
  });

  it.each([
    [0.8, "Where Quality is high, accuracy is nearly always high too."],
    [-0.5, "Where Quality is high, accuracy is often low."],
    [0.05, "A high Quality says little about accuracy."],
    [
      null,
      "One of the two never changes, so they cannot be set against each other.",
    ],
  ])("reads a link of %s between two numbers", (spearman, sentence) => {
    const { text } = compareText(
      {
        label: label("b"),
        kind: "numeric",
        n: 40,
        spearman,
        pearson: spearman,
      },
      "Quality",
    );
    expect(text).toBe(`40 have both scores. ${sentence}`);
  });
});
