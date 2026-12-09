// Real runs carry experiment_name and their own label (`#3`) but no
// experiment_ordinal (model_hub results_catalog.py, dataset_runs.py). Every
// place that names a run's experiment must say what it knows, never
// `#undefined`; the prototype's numbered runs read as before.
import { describe, expect, it } from "vitest";
import {
  experimentRefOf,
  nextRerunLabel,
  openExperimentLabel,
} from "../runLabel";
import { groupOf } from "src/sections/develop-detail/ExperimentTab/leaderboardModel";

const real = {
  run_id: "r3",
  experiment_id: "e1",
  experiment_name: "Ticket triage",
  ordinal: 3,
  label: "#3",
};
const numbered = {
  run_id: "r4",
  experiment_id: "e1",
  experiment_name: "Ticket triage",
  experiment_ordinal: 4,
  label: "#4A",
  letter: "A",
};

describe("naming a run's experiment without its number", () => {
  it("the run menu's door", () => {
    expect(openExperimentLabel(real)).toBe("Open experiment (Ticket triage)");
    expect(openExperimentLabel({ ...real, experiment_name: "  " })).toBe(
      "Open experiment",
    );
    expect(openExperimentLabel(numbered)).toBe("Open experiment #4");
  });

  it("the dataset baseline caption", () => {
    expect(experimentRefOf(real)).toBe("Ticket triage");
    expect(experimentRefOf({ ...real, experiment_name: null })).toBe("");
    expect(experimentRefOf(numbered)).toBe("#4 Ticket triage");
    expect(experimentRefOf({ ...numbered, experiment_name: null })).toBe("#4");
  });

  it("a rerun's label is left to the server when the number is unknown", () => {
    expect(nextRerunLabel(real, [real])).toBeNull();
    expect(nextRerunLabel(numbered, [])).toBe("#4A");
    expect(
      nextRerunLabel(numbered, [
        numbered,
        { ...numbered, run_id: "r5", letter: null, label: "#4B" },
        { ...numbered, run_id: "r6", experiment_id: "e2", letter: "D" },
      ]),
    ).toBe("#4C");
  });

  it("grouping by experiment", () => {
    expect(groupOf(real, "experiment")).toEqual({
      key: "e1",
      label: "Ticket triage",
    });
    expect(
      groupOf({ ...real, experiment_name: null }, "experiment").label,
    ).toBe("Unnamed experiment");
    expect(
      groupOf(
        { ...real, experiment_id: null, experiment_name: null },
        "experiment",
      ).label,
    ).toBe("No experiment");
    expect(
      groupOf({ ...numbered, experiment_name: null }, "experiment").label,
    ).toBe("#4");
  });
});
