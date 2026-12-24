import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { SCENARIOS_DOCS_URL } from "../common";

describe("Scenarios Learn more documentation link", () => {
  it("points to the live environments scenarios-and-trials docs page", () => {
    expect(SCENARIOS_DOCS_URL).toBe(
      "https://docs.futureagi.com/docs/environments/concepts/scenarios-and-trials",
    );
  });

  it("uses SCENARIOS_DOCS_URL in CreateScenarioView instead of the removed simulation path", () => {
    const viewPath = path.resolve(__dirname, "../CreateScenarioView.jsx");
    const source = fs.readFileSync(viewPath, "utf8");
    expect(source).toContain("href={SCENARIOS_DOCS_URL}");
    expect(source).not.toContain("/docs/simulation/concepts/scenarios");
  });
});
