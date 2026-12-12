import { afterEach, describe, expect, it } from "vitest";
import inventory from "../__fixtures__/inventory-classes.json";
import laneAdditions from "../__fixtures__/registry-lane-additions-705.json";
import { SURFACE_BY_ID, surfacesOfOption } from "../launchSurfaces";
import { setLaunchOverrideForTest, surfaceShownIn } from "../launchSwitch";

// The output type and pass threshold chosen when creating an evaluation, on
// both create forms, are their own shown surface. The other eval editor and
// create options stay on the bundle and this claim never reveals them.

const OUTPUT = "evals.createOutputType";
const BUNDLE = "evals.extras";
const OUTPUT_OPTIONS = ["evalcreate:output-type"];
const REST = [
  "editor:error-localization",
  "editor:prompt",
  "editor:few-shot",
  "editor:output-type",
  "editor:composite-weights",
  "evalcreate:type",
  "evalcreate:save-add",
  "groups:add-a-group",
  "test:editor",
];
const state = (experimentsBasic, ids = []) => ({
  launch: true,
  experimentsBasic,
  madeReal: new Set(ids),
});
const shown = (option, current) =>
  surfacesOfOption(option).every((s) => surfaceShownIn(s.id, current));

afterEach(() => setLaunchOverrideForTest(null));
// The switch ships on, so every surface shows (the last block below). The
// cases that pin what the launch gates hide turn it off in the override
// first, so the gates decide as they do with the switch off.
const switchOff = () => setLaunchOverrideForTest({ showUnreleased: false });

describe("eval create output type scope", () => {
  it("gives the create output type its own shown surface", () => {
    expect(SURFACE_BY_ID[OUTPUT]).toMatchObject({
      ships: "shown",
      madeRealBy: "EVAL",
      options: OUTPUT_OPTIONS,
    });
    expect(SURFACE_BY_ID[OUTPUT].parent).toBeUndefined();
    expect(SURFACE_BY_ID[OUTPUT].experiments).toBeUndefined();
    expect(SURFACE_BY_ID[BUNDLE].options).toEqual(REST);
    expect(surfacesOfOption("evalcreate:output-type").map((s) => s.id)).toEqual(
      [OUTPUT],
    );
    expect(laneAdditions).toContainEqual({
      id: OUTPUT,
      slot: "EVAL",
      ships: "shown",
      splitFrom: BUNDLE,
      options: OUTPUT_OPTIONS,
    });
  });

  it("names both create forms, the offered types and the judged cells", () => {
    const { label, gate, why } = SURFACE_BY_ID[OUTPUT];
    expect(label).toMatch(/output type/i);
    expect(gate).toContain("EvalCreatePage");
    expect(gate).toContain("EvalPickerCreateNew");
    expect(gate).toContain("OutputTypeConfig");
    expect(why).toMatch(/Pass\/fail/);
    expect(why).toMatch(/Scoring/);
    expect(why).toMatch(/pass threshold/);
    expect(gate).toContain("OutputTypeConfig on the Create page");
    expect(why).toContain("Create page offers Pass/fail, Scoring and Choices");
    expect(why).toContain("picker's Create new offers Pass/fail and Scoring");
    expect(why).toContain("Choices is not offered in the picker");
  });

  it.each([false, true])(
    "the output type claim reveals nothing beyond the create output type option (experimentsBasic=%s)",
    (basic) => {
      switchOff();
      const revealed = Object.keys(inventory.classes).filter(
        (option) =>
          !shown(option, state(basic)) && shown(option, state(basic, [OUTPUT])),
      );
      // Shown already, so the claim has nothing left to reveal.
      expect(revealed).toEqual([]);
      for (const option of OUTPUT_OPTIONS)
        expect(shown(option, state(basic))).toBe(true);
      for (const option of REST)
        expect(shown(option, state(basic, [OUTPUT]))).toBe(false);
    },
  );

  it.each([false, true])(
    "without the claim the create output type option shows without the claim (experimentsBasic=%s)",
    (basic) => {
      switchOff();
      for (const option of OUTPUT_OPTIONS)
        expect(shown(option, state(basic))).toBe(true);
    },
  );
});

describe("eval create output type scope with showUnreleased on (unreleased parts shown)", () => {
  it("shows the create output type option and the bundle's options without a claim", () => {
    setLaunchOverrideForTest({ showUnreleased: true });
    for (const basic of [false, true]) {
      const hidden = [...OUTPUT_OPTIONS, ...REST].filter(
        (option) => !shown(option, state(basic)),
      );
      expect(hidden, `experimentsBasic=${basic}`).toEqual([]);
    }
  });
});
