// What the picker's version choice does on each host: the dataset,
// experiment, optimization, simulation and task hosts save a pick and run it;
// the workbench runs the evaluation's current settings, so there no version
// can be chosen. An experiment's new binding offers no choice while the new
// experiment pages are off.
import { afterEach, describe, expect, it } from "vitest";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import {
  DEFAULT_VERSION_RUNS_LINE,
  VERSION_CHOICE_BY_SOURCE,
  versionChoiceFor,
} from "../versionPickHosts";

afterEach(() => setLaunchOverrideForTest(null));

describe("what the version choice does on each picker host", () => {
  it("maps each host to a pick or to the default version only", () => {
    expect(VERSION_CHOICE_BY_SOURCE).toEqual({
      dataset: "pick",
      experiment: "pick",
      "run-optimization": "pick",
      task: "pick",
      simulation: "pick",
      "create-simulate": "pick",
      "agent-playground": "pick",
      workbench: "default only",
    });
  });

  it.each([
    ["dataset", "pick"],
    ["experiment", "pick"],
    ["task", "pick"],
    ["simulation", "pick"],
    ["create-simulate", "pick"],
    ["run-optimization", "pick"],
    ["agent-playground", "pick"],
    ["workbench", "default only"],
    ["composite", null],
    ["custom", null],
    [undefined, null],
  ])("%s: %s", (source, choice) => {
    expect(versionChoiceFor(source)).toBe(choice);
    expect(versionChoiceFor(source, { editingBinding: true })).toBe(choice);
  });

  it("offers no version of a composite evaluation on a task, which runs its children's versions", () => {
    expect(versionChoiceFor("task", { isComposite: true })).toBe(
      "default only",
    );
    expect(versionChoiceFor("dataset", { isComposite: true })).toBe("pick");
  });

  it("says why a version cannot be changed", () => {
    expect(DEFAULT_VERSION_RUNS_LINE).toBe(
      "A version can't be chosen here. This evaluation runs with its current settings.",
    );
  });

  it("offers an experiment's new binding no choice while the new experiment pages are off", () => {
    setLaunchOverrideForTest({
      launch: true,
      showUnreleased: false,
      experimentsBasic: false,
      madeReal: [],
    });
    expect(versionChoiceFor("experiment")).toBeNull();
    expect(versionChoiceFor("experiment", { editingBinding: true })).toBe(
      "pick",
    );
    expect(versionChoiceFor("dataset")).toBe("pick");
    expect(versionChoiceFor("run-optimization")).toBe("pick");
    expect(versionChoiceFor("task")).toBe("pick");
    expect(versionChoiceFor("simulation")).toBe("pick");
    expect(versionChoiceFor("create-simulate")).toBe("pick");
    expect(versionChoiceFor("workbench")).toBe("default only");

    setLaunchOverrideForTest({
      launch: true,
      showUnreleased: false,
      experimentsBasic: true,
      madeReal: [],
    });
    expect(versionChoiceFor("experiment")).toBe("pick");
  });
});
