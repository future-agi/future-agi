import { describe, expect, it } from "vitest";
import {
  agoText,
  agreementText,
  answerBasis,
  answerName,
  answerNote,
  answerTitle,
  apartText,
  average,
  beforeText,
  changeCell,
  changeSentence,
  compareText,
  crossedAnswers,
  differText,
  endUsersText,
  giversText,
  headline,
  itemsText,
  lengthText,
  matchesByChance,
  number,
  percent,
  sortRows,
  standingText,
  whereMissing,
  whereNote,
  whereSentence,
  whereShown,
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
const say = (report) => answerTitle(withScale(report));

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

  it("writes averages of one scale to the same number of places", () => {
    expect(average(3, "star")).toBe("3.0");
    expect(average(2.74, "star")).toBe("2.7");
    expect(average(0.2, "numeric", { min: 0, max: 1 })).toBe("0.20");
    expect(average(76.96, "numeric", { min: 0, max: 100 })).toBe("77.0");
    expect(average(4210, "numeric", { min: 0, max: 9000 })).toBe("4,210");
    // Nothing says how fine a number without a scale is.
    expect(average(12, "numeric", { min: null, max: null })).toBe("12");
    expect(average(null, "star")).toBe("—");
  });

  it("names a range by its length", () => {
    const from = "2026-11-01T00:00:00Z";
    expect(lengthText({ start: from, end: "2026-12-01T00:00:00Z" })).toBe(
      "30 days",
    );
    // "Past 30D" is thirty days and what has passed of today, in its last hour
    // too; a range picked by the day ends with the last second of one.
    expect(lengthText({ start: from, end: "2026-12-01T22:30:00Z" })).toBe(
      "30 days",
    );
    expect(lengthText({ start: from, end: "2026-12-01T23:20:00Z" })).toBe(
      "30 days",
    );
    expect(lengthText({ start: from, end: "2026-11-07T23:59:59Z" })).toBe(
      "7 days",
    );
    // The seven days before a week whose eighth day is almost over.
    expect(
      beforeText({
        start: "2026-12-11T00:55:00Z",
        end: "2026-12-19T00:00:00Z",
      }),
    ).toBe("the 7 days before");
    expect(lengthText({ start: from, end: "2026-11-02T00:00:00Z" })).toBe(
      "day",
    );
    expect(lengthText({ start: from, end: "2026-11-02T12:00:00Z" })).toBe(
      "36 hours",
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
    ).toEqual({ figure: "72.0", rest: "on average, 0 to 100" });
  });

  it("says of written answers what the score's own page says first", () => {
    const row = (said_most) =>
      headline(overviewRow("w", { kind: "text", n: 74, said_most }));
    expect(row({ text: "Too long", n: 17 })).toEqual({
      figure: "23%",
      rest: "“Too long”",
    });
    // Nothing was written twice: it is the latest, and says so.
    expect(row({ text: "Too long", n: 1 })).toEqual({
      figure: "",
      rest: "Latest: “Too long”",
    });
    expect(row(null)).toEqual({ figure: "", rest: "—" });
  });

  it("names two categories where neither stands out", () => {
    const second = { value: 0.28, category: "Too long" };
    expect(
      headline(
        overviewRow("c", {
          headline: { value: 0.3, category: "Missing step", second },
        }),
      ),
    ).toEqual({ figure: "30%", rest: "Missing step, 28% Too long" });
  });

  it("puts what got worse first, else goes by one column", () => {
    const rows = [
      overviewRow("t", { n: 519, differ: 23, last_at: "2026-11-05T09:00:00Z" }),
      overviewRow("a", {
        n: 298,
        change: { delta: 6, clear: true, better: null },
        last_at: "2026-11-05T11:00:00Z",
      }),
      overviewRow("s", {
        n: 261,
        differ: 38,
        change: { delta: -0.3, clear: true, better: false },
      }),
    ];
    const names = (by) => sortRows(rows, by).map((row) => row.label.name);
    expect(names("")).toEqual(["Quality", "Helpful", "helpfulness"]);
    expect(names("answers")).toEqual(["Helpful", "helpfulness", "Quality"]);
    expect(names("differ")).toEqual(["Quality", "Helpful", "helpfulness"]);
    expect(names("last")).toEqual(["helpfulness", "Quality", "Helpful"]);
    expect(names("name").at(-1)).toBe("Quality");
    // An order nobody knows is none.
    expect(names("price")).toEqual(names(""));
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
    expect(up).toMatchObject({
      text: "8 points up",
      tone: "good",
      was: "was 68%",
    });
    expect(up.hint).toBe(
      "The 30 days before: 68% of 380 answers. More than chance would explain.",
    );
    expect(
      changeCell(thumbs({ delta: -0.01, clear: true, better: false }), against),
    ).toMatchObject({ text: "1 point down", tone: "bad" });
    // What it was stands there all the same, and claims nothing.
    expect(
      changeCell(thumbs({ delta: 0.08, clear: false, better: null }), against),
    ).toEqual({
      was: "was 68%",
      hint: "The 30 days before: 68% of 380 answers. The difference is small enough to be chance.",
    });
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
    expect(changeCell(risk, against).hint).toMatch(/71\.0 from 1 answer\./);
  });

  it("does not call a change what the page would show as none", () => {
    const tiny = (value) =>
      changeCell(
        thumbs(
          { delta: 0.002, clear: true, better: true },
          { before: { n: 380, value } },
        ),
        against,
      );
    expect(tiny(0.758)).toEqual({
      was: "was 76%",
      hint: "The 30 days before: 76% of 380 answers. The same.",
    });
    // 76% and 75% are not the same to read, however close they are.
    expect(tiny(0.754).hint).toMatch(/75% of 380 answers\. The difference/);
  });

  it("names the answer that moved under a result that did not", () => {
    const stars = (moved_answer, rest) =>
      overviewRow("s", {
        kind: "numeric",
        headline: { value: 3.2, category: null },
        scale: { min: 1, max: 5 },
        before: { n: 231, value: 3.5 },
        change: { delta: -0.31, clear: false, better: null },
        moved_answer,
        ...rest,
      });
    const lowest = { answer: "1", now: 0.15, before: 0.056, better: false };
    expect(changeCell(stars(lowest), against)).toEqual({
      text: "1 star: 15%",
      was: "up from 6%",
      tone: "bad",
      hint: "The 30 days before: 3.5 from 231 answers. The difference is small enough to be chance. That the share of 1 star went from 6% to 15% is more than chance would explain.",
    });
    // No more than the page shows, and no side where the score takes none.
    expect(
      changeCell(stars({ ...lowest, now: 0.059 }), against),
    ).not.toHaveProperty("text");
    expect(
      changeCell(
        overviewRow("c", {
          headline: { value: 0.46, category: "Correct" },
          before: { n: 159, value: 0.48 },
          change: { delta: -0.02, clear: false, better: null },
          moved_answer: {
            answer: "Wrong",
            now: 0.1,
            before: 0.22,
            better: null,
          },
        }),
        against,
      ),
    ).toMatchObject({
      text: "“Wrong”: 10%",
      was: "down from 22%",
      tone: "known",
    });
    // What is worse stands first in the list, in an answer too.
    const rows = [overviewRow("t", { n: 500 }), stars(lowest, { n: 254 })];
    expect(sortRows(rows, "").map((row) => row.label.name)).toEqual([
      "Quality",
      "Helpful",
    ]);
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
      ).was,
    ).toBe("was 12 answers");
  });

  it("says of one giver's scores only that this one gave none", () => {
    const none = (givenBy) =>
      changeCell(thumbs(null, { before: null }), { ...against, givenBy }).hint;
    expect(none({ source: "", person: null })).toMatch(/^Nobody gave/);
    expect(none({ source: "end_user", person: null })).toBe(
      "End users did not give this score in the 30 days before.",
    );
    const asha = { source: "human", person: { id: "asha", name: "Asha Rao" } };
    expect(none(asha)).toBe(
      "Asha Rao did not give this score in the 30 days before.",
    );
    // One who gave nothing in the range has no name in its answer.
    expect(none({ ...asha, person: { id: "asha", name: null } })).toMatch(
      /^That person did not give/,
    );
    expect(
      changeSentence(
        withScale(thumbsReport({ details: { before: null } })),
        asha,
      ),
    ).toBe("Asha Rao did not give this score in the 30 days before.");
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
  const averaged = thumbsReport({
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
  });
  const written = (n) =>
    thumbsReport({ distribution: { label: label("w"), kind: "text", n } });

  it("starts with its name, in one form for each kind", () => {
    expect(say(thumbsReport())).toBe("Helpful: 75% thumbs up");
    expect(say(starReport([1, 0, 2, 4, 3]))).toBe("Quality: 3.8 of 5 stars");
    expect(say(averaged)).toBe("helpfulness: 72.4 on average");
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
    ).toBe("Verdict: 61% Correct");
    expect(say(written(38))).toBe("Why: 38 written answers");
  });

  it("says what the title is made of, and on what scale", () => {
    expect(answerBasis(withScale(thumbsReport()))).toBe("From 4 answers");
    expect(answerBasis(withScale(averaged))).toBe("From 1,208 answers");
    expect(answerNote(withScale(averaged))).toBe("On a scale of 0 to 100.");
    // Said already, or nothing to say.
    expect(answerBasis(withScale(written(38)))).toBe("");
    expect(answerBasis(withScale(starReport([0, 0, 0, 1, 0])))).toBe("");
    expect(answerNote(withScale(starReport([1, 0, 0, 1, 0])))).toBe("");
    expect(answerNote(withScale(thumbsReport()))).toBe("");
  });

  it("says so where answers lie outside the scale", () => {
    // As a request can send them: they count, and have no bar.
    const stars = starReport([0, 1, 1, 1, 2]);
    Object.assign(stars.distribution, { n: 8, min: -2, max: 9 });
    expect(answerNote(withScale(stars))).toBe(
      "3 answers outside 1 to 5 stars count in the average, and in no bar.",
    );
    expect(worstAnswer(stars).text).toBe(
      "The lowest bar, 2 stars, was given once, on",
    );
    const given = (min, max) => {
      const report = withScale(averaged);
      return answerNote({
        ...report,
        distribution: { ...report.distribution, min, max },
      });
    };
    expect(given(12, 2500)).toBe(
      "On a scale of 0 to 100, but the answers go from 12 to 2,500.",
    );
    expect(given(0, 100)).toBe("On a scale of 0 to 100.");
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
    expect(say(thumbsReport(one("down")))).toBe(
      "Helpful: one answer, thumbs down",
    );
    expect(say(thumbsReport(one("up")))).toBe("Helpful: one answer, thumbs up");
    expect(say(starReport([0, 0, 0, 1, 0]))).toBe(
      "Quality: one answer, 4 of 5 stars",
    );
    expect(say(written(1))).toBe("Why: 1 written answer");
  });

  it("names two answers where chance could have put either first", () => {
    const close = withScale(
      thumbsReport({
        distribution: { label: label("c"), n: 88 },
        details: {
          headline: {
            value: 26 / 88,
            category: "Missing step",
            second: { value: 25 / 88, category: "Too long" },
          },
          before: { n: 47, value: 0.21 },
        },
      }),
    );
    expect(answerTitle(close)).toBe("Verdict: 30% Missing step, 28% Too long");
    expect(answerNote(close)).toBe(
      "“Missing step” is not clearly ahead: chance alone could have put “Too long” first.",
    );
    // The period before says which of them it is about.
    expect(changeSentence(close)).toBe(
      "In the 30 days before “Missing step” was 21% of 47 answers: no clear change.",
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
    const was = "In the 30 days before it was 68% of 380 answers:";
    expect(change(0.08, true)).toBe(
      `${was} 8 points up since, more than chance explains.`,
    );
    expect(change(-0.08, true)).toBe(
      `${was} 8 points down since, more than chance explains.`,
    );
    expect(change(0.05, false)).toBe(`${was} no clear change.`);
    expect(change(0.001, false, { n: 380, value: 0.749 })).toBe(
      "In the 30 days before it was 75% of 380 answers: the same.",
    );
    expect(
      changeSentence(
        withScale(
          starReport([38, 36, 61, 77, 42], {
            details: {
              before: { n: 231, value: 3.5 },
              change: { delta: -0.31, clear: false, better: null },
              moved_answer: {
                answer: "1",
                now: 0.15,
                before: 0.056,
                better: false,
              },
            },
          }),
        ),
      ),
    ).toBe(
      "In the 30 days before it was 3.5, from 231 answers: no clear change, but 1 star rose from 6% to 15% of the answers.",
    );
    expect(
      changeSentence(
        withScale(
          thumbsReport({
            distribution: { label: label("w"), kind: "text" },
            details: { before: { n: 1, value: null }, change: null },
          }),
        ),
      ),
    ).toBe("In the 30 days before there was 1.");
    expect(
      changeSentence(withScale(thumbsReport({ details: { before: null } }))),
    ).toBe("Nobody gave this score in the 30 days before.");
    expect(
      changeSentence(
        withScale(
          thumbsReport({ details: { before: null, before_too_many: true } }),
        ),
      ),
    ).toBe("The 30 days before hold too many answers to compare with.");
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
      "In the 30 days before it was 3.5, from 229 answers: 0.3 stars down since, more than chance explains.",
    );
  });

  it("points to the answers most worth opening", () => {
    expect(worstAnswer(thumbsReport())).toEqual({
      index: 1,
      count: 1,
      text: "Thumbs down was given once, on",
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
    beyond_chance: true,
    typical_gap: null,
    random_gap: null,
    differ: 18,
    differences: [],
    ...rest,
  });
  const thumbs = { label: label("t"), kind: "categorical" };
  const stars = { label: label("s"), kind: "numeric" };

  it("leads with the count, and names the measure only in the hint", () => {
    const { fact, means, hint } = agreementText(reviewers(), thumbs);
    expect(fact).toBe(
      "They agree on 82 of 100 traces; by chance it would be about 50.",
    );
    expect(means).toBe(
      "Far better than chance, with some differences to settle.",
    );
    expect(hint).toMatch(/^Krippendorff's alpha 0\.64/);
    expect(`${fact} ${means}`).not.toMatch(/alpha|kappa|Krippendorff/i);
  });

  it.each([
    [0.9, "One reviewer's answer says what the others would."],
    [0.45, "Better than chance, not enough to rely on one reviewer."],
    [0.2, "Little better than chance: settle what the answers mean first."],
  ])("says what an alpha of %s means", (alpha, means) => {
    expect(agreementText(reviewers({ alpha }), thumbs).means).toBe(means);
  });

  it("does not take luck for agreement", () => {
    const luck = { alpha: 0.4, beyond_chance: false };
    const few = { n: 7, items: items(7), agreed: 5, expected: 3.9 };
    expect(agreementText(reviewers({ ...luck, ...few }), thumbs)).toMatchObject(
      {
        fact: "They agree on 5 of 7 traces; by chance it would be about 4.",
        means:
          "Too few shared traces to tell whether that is more than chance.",
      },
    );
    expect(
      agreementText(reviewers({ ...luck, ...few, agreed: 7 }), thumbs),
    ).toMatchObject({
      fact: "They agree on all 7 traces.",
      means: "Too few shared traces to tell whether that is more than chance.",
    });
    // Enough to see that they agree, and not to prove it: no advice for people
    // who do not understand each other.
    expect(
      agreementText(
        reviewers({ ...luck, n: 36, items: items(0, 0, 36) }),
        thumbs,
      ).means,
    ).toBe("Probably more than chance: 36 sessions are too few to be sure.");
    // Of a hundred, no clear agreement is what there is to know.
    expect(
      agreementText(reviewers({ ...luck, alpha: 0.19 }), thumbs).means,
    ).toBe("Not clearly more than chance: settle what the answers mean first.");
  });

  it("measures numbers by how far they are apart", () => {
    const apart = { typical_gap: 0.62, random_gap: 1.3, agreed: 41 };
    expect(
      agreementText(reviewers(apart), stars, { min: 1, max: 5 }).fact,
    ).toBe(
      "They gave the same stars on 41 of 100 traces. Their answers are 0.6 stars apart on average; two picked at random would be 1.3 stars apart.",
    );
    expect(
      agreementText(
        reviewers(apart),
        { label: label("a"), kind: "numeric" },
        { min: 0, max: 10 },
      ).fact,
    ).toBe(
      "Two or more people scored 100 traces. Their answers are 0.6 apart on average; two picked at random would be 1.3 apart.",
    );
  });

  it("claims nothing from nothing, little or one kind of answer", () => {
    expect(
      agreementText(reviewers({ n: 0, items: items(), agreed: 0 }), thumbs),
    ).toEqual({
      fact: "Nothing here was scored by two people, so nothing says whether they agree.",
      means: "",
      hint: "",
    });
    expect(
      agreementText(
        reviewers({ n: 1, items: items(1), agreed: 0, alpha: 0 }),
        thumbs,
      ),
    ).toEqual({
      fact: "Two or more people scored 1 trace: too few to say whether they agree.",
      means: "",
      hint: "",
    });
    // One answer only was ever given: nothing measures how much that says.
    expect(
      agreementText(
        reviewers({ n: 12, items: items(12), agreed: 12, alpha: null }),
        thumbs,
      ),
    ).toEqual({ fact: "They agree on all 12 traces.", means: "", hint: "" });
  });

  it("does not call spans and sessions traces", () => {
    expect(
      agreementText(reviewers({ items: items(0, 0, 100) }), thumbs).fact,
    ).toMatch(/of 100 sessions/);
    expect(
      agreementText(reviewers({ items: items(60, 40) }), thumbs).fact,
    ).toMatch(/of 100 items/);
  });
});

describe("who is apart from the others", () => {
  it("says how far and on how many", () => {
    const thumbs = { label: label("t"), kind: "categorical" };
    const stars = { label: label("s"), kind: "numeric" };
    const scale = { min: 1, max: 5 };
    expect(apartText({ n: 34, delta: -0.82 }, stars, scale)).toBe(
      "0.8 stars below the others on the 34 they share",
    );
    expect(apartText({ n: 45, delta: 0.16 }, thumbs)).toBe(
      "16 points above the others on the 45 they share",
    );
    expect(apartText(null, stars, scale)).toBe("");
    // Too little to show in a number.
    expect(apartText({ n: 900, delta: 0.01 }, stars, scale)).toBe("");
  });
});

describe("where a score differs", () => {
  const period = (n, value) => ({ n, value });
  const delivery = (rest) => ({
    value: "Delivery",
    now: period(177, 0.47),
    before: period(111, 0.66),
    rest: period(342, 0.74),
    rest_before: period(332, 0.68),
    differs: true,
    moved: false,
    ...rest,
  });
  const where = (one, top = { key: "topic", value: "Delivery" }) => ({
    status: "ok",
    top,
    keys: [{ key: "topic", values: [one] }],
  });
  const sentence = (one, report = thumbsReport()) => {
    const { before, name, after } = whereSentence(where(one), report);
    return `${before}${name}${after}`;
  };

  it("names the group that stands out, and only what is no chance", () => {
    expect(sentence(delivery())).toBe(
      "Traces with topic “Delivery” stand out: 47% thumbs up (66% before), all others 74% (68% before).",
    );
    // What it was from a few answers says nothing.
    expect(sentence(delivery({ before: period(6, 1) }))).toBe(
      "Traces with topic “Delivery” stand out: 47% thumbs up, all others 74%.",
    );
    expect(sentence(delivery({ moved: true }))).toBe(
      "Traces with topic “Delivery” fell from 66% to 47% while all others rose from 68% to 74%.",
    );
    expect(
      sentence(delivery({ moved: true, rest_before: period(332, 0.741) })),
    ).toMatch(/while all others stayed at 74%\.$/);
    expect(
      sentence(
        delivery({
          now: period(99, 2.74),
          rest: period(162, 3.49),
          before: null,
        }),
        starReport([1, 1, 1, 1, 1]),
      ),
    ).toBe(
      "Traces with topic “Delivery” stand out: 2.7 stars, all others 3.5.",
    );
    expect(whereSentence(where(delivery(), null), thumbsReport())).toBeNull();
  });

  it("says beside a group what sets it apart, and whether that is bad", () => {
    const thumbs = { label: label("t"), kind: "categorical" };
    const number = { label: label("a"), kind: "numeric" };
    expect(whereNote(delivery(), thumbs)).toEqual({
      text: "27 points below the rest",
      isWorse: true,
    });
    expect(whereNote(delivery({ moved: true }), thumbs).text).toBe(
      "27 points below the rest; 19 points down, unlike the rest",
    );
    expect(whereNote(delivery({ differs: false }), thumbs)).toEqual({
      text: "",
      isWorse: false,
    });
    // Lower may be better: a number does not say.
    expect(whereNote(delivery(), number, { min: 0, max: 1 })).toEqual({
      text: "0.27 below the rest",
      isWorse: false,
    });
  });

  it("says why it is not known whether there are groups", () => {
    const missing = (status) => whereMissing({ status, keys: [] });
    expect(missing("too_many")).toMatch(/A shorter one can be\.$/);
    expect(missing("unavailable")).toMatch(/could not be read just now/);
    // Known, and there are none: nothing to say.
    expect(missing("ok")).toBe("");
    expect(missing("too_few")).toBe("");
  });

  it("does not compare one group with nothing", () => {
    const alone = where(delivery({ differs: false }), null);
    expect(whereShown(alone.keys)).toEqual([]);
    const { keys } = where(delivery());
    expect(whereShown(keys)).toEqual(keys);
  });
});

describe("how the differences stand", () => {
  const say = (differ, tied, answered) =>
    differText({ differ, tied }, answered);

  it("tells the open ones from those with a majority", () => {
    expect(say(23, 16)).toBe(
      "The reviewers differ on 23, 16 of them open: no answer has more than half.",
    );
    expect(say(5, 5)).toBe(
      "The reviewers differ on 5, all open: no answer has more than half.",
    );
    expect(say(1, 1)).toBe(
      "The reviewers differ on 1, and it is open: no answer has more than half.",
    );
    expect(say(3, 0)).toBe(
      "The reviewers differ on 3. On each of them more than half gave the same answer.",
    );
    expect(say(1, 0)).toBe(
      "The reviewers differ on 1, and more than half gave the same answer.",
    );
    // Only the end users say otherwise: the list says so itself.
    expect(say(0, 0)).toBe("");
  });

  it("says how far the reader has come", () => {
    expect(say(23, 16, 4)).toMatch(/ You have answered 4 of them\.$/);
    expect(say(5, 5, 5)).toMatch(/ You have answered all of them\.$/);
  });

  it("heads those that are not open", () => {
    expect(standingText("opposed", 12)).toBe(
      "12 where the end user says otherwise",
    );
    expect(standingText("opposed", null)).toBe(
      "Where the end user says otherwise",
    );
    expect(standingText("settled", 7)).toBe(
      "7 settled: more than half gave the same answer",
    );
  });
});

describe("reviewers and end users", () => {
  const thumbs = { label: label("t"), kind: "categorical" };
  const shared = (rest) => ({
    n: 70,
    items: items(70),
    same: 49,
    differ: 21,
    reviewers_mean: null,
    end_users_mean: null,
    opposed: [
      { reviewers: ["down"], end_user: ["up"], n: 10 },
      { reviewers: ["up"], end_user: ["down"], n: 2 },
    ],
    ...rest,
  });

  it("says who said what where they are of two minds", () => {
    expect(endUsersText(shared(), thumbs)).toEqual({
      fact: "They gave the same answer on 49 of 70 traces.",
      detail:
        "On 10 the end user said thumbs up and every reviewer thumbs down; on 2 it was the other way round. On 9 the reviewers differ among themselves.",
    });
  });

  it("names categories, and only what there is", () => {
    expect(
      endUsersText(
        shared({
          same: 68,
          differ: 2,
          opposed: [{ reviewers: ["Wrong"], end_user: ["Correct"], n: 2 }],
        }),
        { label: label("c"), kind: "categorical" },
      ).detail,
    ).toBe("On 2 the end user said “Correct” and every reviewer “Wrong”.");
    expect(
      endUsersText(shared({ same: 69, differ: 1, opposed: [] }), thumbs).detail,
    ).toBe("On 1 the reviewers differ among themselves.");
  });

  it("sets averages against each other for stars", () => {
    expect(
      endUsersText(
        shared({ reviewers_mean: 3.21, end_users_mean: 4.08, opposed: [] }),
        { label: label("s"), kind: "numeric" },
        { min: 1, max: 5 },
      ).detail,
    ).toBe("On average the reviewers gave 3.2 stars, the end users 4.1.");
  });

  it("has nothing to add where they all say the same", () => {
    expect(
      endUsersText(shared({ n: 5, items: items(5), same: 5 }), thumbs),
    ).toEqual({
      fact: "They gave the same answer on all 5 traces.",
      detail: "",
    });
    expect(
      endUsersText(shared({ n: 1, items: items(0, 0, 1), same: 1 }), thumbs)
        .fact,
    ).toBe("They gave the same answer on 1 session.");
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
        pairs: Array(10).fill({ trace_id: "t1", span_id: null }),
      },
      "Judge",
    );
    expect(text).toBe(
      "10 traces have both scores, and the two say the same on 8. By chance it would be about 5.",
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
      pairs: [{ span_id: null }, { span_id: "s1" }],
    };
    expect(crossedAnswers(agreement)).toEqual({
      rows: ["Too long"],
      columns: ["Correct", "Wrong"],
    });
    expect(compareText(agreement, "Problems")).toEqual({
      text: "13 items have both scores. The two use different answers: the table shows which go together.",
      hint: "",
    });
  });

  it.each([
    [0.8, 40, "Where Quality is high, accuracy is nearly always high too."],
    [-0.5, 40, "Where Quality is high, accuracy is often low."],
    [0.1, 900, "A high Quality says little about accuracy."],
    [
      null,
      40,
      "One of the two never changes, so they cannot be set against each other.",
    ],
    // Chance alone links as many as strongly.
    [0.3, 40, "Quality and accuracy do not clearly go together."],
    [
      -0.6,
      15,
      "That is too few to tell whether Quality and accuracy go together.",
    ],
    [0.8, 15, "Where Quality is high, accuracy is nearly always high too."],
  ])("reads a link of %s between %s of two numbers", (link, n, sentence) => {
    const { text } = compareText(
      {
        label: label("b"),
        kind: "numeric",
        n,
        spearman: link,
        pearson: link,
        points: [{ x: 1, y: 2, trace_id: "t1", span_id: "s1" }],
      },
      "Quality",
    );
    expect(text).toBe(`${n} spans have both scores. ${sentence}`);
  });
});
