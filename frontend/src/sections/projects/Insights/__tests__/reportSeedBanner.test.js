import { describe, expect, it } from "vitest";
import {
  askReportBack,
  categoryReportBack,
  comparesText,
  seedBanner,
} from "../reportSeedBanner";

// An explanation's report seed, as topics/why/whyApi.js reportSeed builds it.
const explanation = (extra = {}) => ({
  unit: "traces",
  source: "Change explanation",
  title: "Why did Refund status drop?",
  explanationId: "e1",
  windows: {
    before: ["2026-11-19T00:00:00", "2026-11-26T00:00:00"],
    after: ["2026-11-26T00:00:00", "2026-12-03T00:00:00"],
  },
  split: { lane: "prompt", value: "v2.4", label: "Prompt v2.4" },
  ...extra,
});

describe("the hub's New report banner", () => {
  // A report that reads one population: the banner promises no comparison.
  it("names the explanation and the way back, and no comparison", () => {
    expect(seedBanner(explanation(), "p1")).toEqual({
      text: "From Why did Refund status drop?",
      label: "Back to the explanation",
      href: "/dashboard/insights/p1/reports/why/e1",
    });
  });

  // A report that compares the two sides as groups says so.
  it("names the two groups a before/after report compares", () => {
    const compare = {
      a: { label: "Prompt v2.4", window: explanation().windows.after },
      b: { label: "earlier versions", window: explanation().windows.before },
    };
    expect(seedBanner(explanation({ compare }), "p1").text).toBe(
      "From Why did Refund status drop? · compares Prompt v2.4 with earlier versions",
    );
    // Groups split by the version each unit ran need no days.
    const split = {
      a: { label: "Prompt v2.4" },
      b: { label: "earlier versions" },
      split: { lane: "prompt", value: "v2.4-id" },
    };
    expect(seedBanner(explanation({ compare: split }), "p1").text).toBe(
      "From Why did Refund status drop? · compares Prompt v2.4 with earlier versions",
    );
  });

  it("compares the days after the change with the days before without a split", () => {
    expect(comparesText(explanation({ split: null }))).toBe(
      "Nov 26 – Dec 2 with Nov 19 – Nov 25",
    );
    expect(comparesText(explanation({ split: null, windows: null }))).toBe("");
  });

  it("calls a model split's other side the other models", () => {
    const split = { lane: "model", value: "gpt-4o", label: "gpt-4o" };
    expect(comparesText(explanation({ split }))).toBe(
      "gpt-4o with other models",
    );
  });

  it("keeps an explanation's own in-app way back", () => {
    const back = {
      label: "Back",
      href: "/dashboard/insights/p1/reports/why/e9",
    };
    expect(seedBanner(explanation({ back }), "p1").href).toBe(back.href);
  });

  it("shows where a topic, Ask or a report category handed it over", () => {
    const back = {
      label: "Back to the answers",
      href: "/dashboard/insights/p1/ask?run=r1",
      from: "From Ask: Was it resolved?",
    };
    expect(seedBanner({ source: "Instant eval: x", back }, "p1")).toEqual({
      text: "From Ask: Was it resolved?",
      label: "Back to the answers",
      href: "/dashboard/insights/p1/ask?run=r1",
    });
  });

  // The ways back an Ask run's answers and a report's category hand over.
  it("leads a report from Ask back to the answers", () => {
    const place = { pathname: "/dashboard/insights/p1/ask", search: "?run=r1" };
    const seed = { back: askReportBack(place, "Was it resolved?") };
    expect(seedBanner(seed, "p1")).toEqual({
      text: "From Ask: Was it resolved?",
      label: "Back to the answers",
      href: "/dashboard/insights/p1/ask?run=r1",
    });
  });

  it("leads a report from a category back to the report", () => {
    const place = {
      pathname: "/dashboard/insights/p1/reports",
      search: "?report=c1&category=refunds",
    };
    const seed = { back: categoryReportBack(place, "Refunds") };
    expect(seedBanner(seed, "p1")).toEqual({
      text: "From this report: Refunds",
      label: "Back to the report",
      href: "/dashboard/insights/p1/reports?report=c1&category=refunds",
    });
  });

  it("shows nothing for a way back out of the app or a seed that says none", () => {
    const away = { label: "Back", href: "https://example.com", from: "From X" };
    expect(seedBanner({ back: away }, "p1")).toBeNull();
    expect(seedBanner({ source: "Sessions" }, "p1")).toBeNull();
    expect(seedBanner(null, "p1")).toBeNull();
  });
});
