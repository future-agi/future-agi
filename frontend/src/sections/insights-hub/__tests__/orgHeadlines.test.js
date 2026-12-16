import { describe, expect, it } from "vitest";
import { headlineText, headlinesFrom } from "../orgHeadlines";

// Rows of the All projects read (E21), as much of each as the cards use.
const row = (id, value, label = "Resolution rate") => ({
  project_id: id,
  name: id,
  measure: value === undefined ? null : { id: "resolution_rate", label, value },
});

describe("each project's headline measure on its pick card", () => {
  it("reads the rate Topics measured as a whole percent", () => {
    const byProject = headlinesFrom({
      projects: [row("p1", 0.712), row("p2", 0.5)],
    });
    // Its window named, beside the card's 30-day count.
    expect(byProject.get("p1")).toEqual({
      label: "Resolution rate · 7 days",
      text: "71%",
    });
    expect(byProject.get("p2").text).toBe("50%");
  });

  it("leaves out a project Topics measured nothing for", () => {
    const byProject = headlinesFrom({
      projects: [row("p1", null), row("p2", undefined), row("p3", 0)],
    });
    expect(byProject.has("p1")).toBe(false);
    expect(byProject.has("p2")).toBe(false);
    // Nothing resolved is a measured 0%, not a missing measure.
    expect(byProject.get("p3").text).toBe("0%");
  });

  it("reads nothing from an empty or missing result", () => {
    expect(headlinesFrom(undefined).size).toBe(0);
    expect(headlinesFrom({ projects: [] }).size).toBe(0);
    expect(headlineText(Number.NaN)).toBeNull();
  });
});
