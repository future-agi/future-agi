// "Also here" points at another experiment on the dataset that compares more
// frameworks. Real runs carry experiment_name but no experiment_ordinal
// (model_hub results_catalog.py), so the line and its link name the
// experiment they know and never print `#undefined`.
import { describe, expect, it } from "vitest";
import { alsoHereOf } from "../LeaderboardAnswer";

const framework = (experimentId, name, createdAt, extra = {}) => ({
  run_id: `${experimentId}-${name}`,
  experiment_id: experimentId,
  created_at: createdAt,
  config: { kind: "code", framework: { name } },
  ...extra,
});
const pool = (extra = {}) => [
  framework("e-new", "LangGraph", "2026-11-18T10:00:00Z", {
    experiment_name: "Latest",
  }),
  ...["LangGraph", "CrewAI", "ADK"].map((name) =>
    framework("e-old", name, "2026-11-17T10:00:00Z", extra),
  ),
];

describe("Also here, for runs without an experiment number", () => {
  it("names the other experiment", () => {
    const also = alsoHereOf(pool({ experiment_name: "Framework bake-off" }));
    expect(also.experimentId).toBe("e-old");
    expect(also.label).toBe("Framework bake-off");
    expect(also.text).toBe(
      "Also here: Framework bake-off compares 3 frameworks",
    );
  });

  it("says another experiment when it has no name", () => {
    const also = alsoHereOf(pool());
    expect(also.label).toBe("experiment");
    expect(also.text).toBe(
      "Also here: another experiment compares 3 frameworks",
    );
  });

  it("keeps the number when the runs carry one", () => {
    const also = alsoHereOf(
      pool({ experiment_ordinal: 3, experiment_name: "Framework bake-off" }),
    );
    expect(also.label).toBe("#3");
    expect(also.text).toBe("Also here: #3 compares 3 frameworks");
  });
});
