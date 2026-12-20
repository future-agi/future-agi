import { afterEach, describe, expect, it } from "vitest";
import inventory from "../__fixtures__/inventory-classes.json";
import laneAdditions from "../__fixtures__/registry-lane-additions-705.json";
import { SURFACE_BY_ID, surfacesOfOption } from "../launchSurfaces";
import { setLaunchOverrideForTest, surfaceShownIn } from "../launchSwitch";

// A refused evaluation name, said at the Name field of both create forms, is
// its own shown surface. The other eval editor and create options stay on
// the bundle and a name claim never reveals them.

const NAME = "evals.createName";
const BUNDLE = "evals.extras";
const NAME_OPTIONS = ["evalcreate:name"];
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

describe("eval create name scope", () => {
  it("gives the create-name refusal its own shown surface", () => {
    expect(SURFACE_BY_ID[NAME]).toMatchObject({
      ships: "shown",
      madeRealBy: "EVAL",
      options: NAME_OPTIONS,
    });
    expect(SURFACE_BY_ID[NAME].parent).toBeUndefined();
    expect(SURFACE_BY_ID[NAME].experiments).toBeUndefined();
    expect(SURFACE_BY_ID[BUNDLE].options).toEqual(REST);
    expect(surfacesOfOption("evalcreate:name").map((s) => s.id)).toEqual([
      NAME,
    ]);
    expect(laneAdditions).toContainEqual({
      id: NAME,
      slot: "EVAL",
      ships: "shown",
      splitFrom: BUNDLE,
      options: NAME_OPTIONS,
    });
  });

  it("names both create forms and the publish rules", () => {
    const { label, gate, why } = SURFACE_BY_ID[NAME];
    expect(label).toMatch(/\bname\b/i);
    expect(gate).toContain("EvalCreatePage");
    expect(gate).toContain("EvalPickerCreateNew");
    expect(why).toMatch(/organization/);
    expect(why).toContain("eval-templates/{id}/update/");
  });

  it.each([false, true])(
    "the name claim reveals nothing beyond the create-name option (experimentsBasic=%s)",
    (basic) => {
      switchOff();
      const revealed = Object.keys(inventory.classes).filter(
        (option) =>
          !shown(option, state(basic)) && shown(option, state(basic, [NAME])),
      );
      // Shown already, so the claim has nothing left to reveal.
      expect(revealed).toEqual([]);
      for (const option of NAME_OPTIONS)
        expect(shown(option, state(basic))).toBe(true);
      for (const option of REST)
        expect(shown(option, state(basic, [NAME]))).toBe(false);
    },
  );

  it.each([false, true])(
    "without the claim the create-name option shows without the claim (experimentsBasic=%s)",
    (basic) => {
      switchOff();
      for (const option of NAME_OPTIONS)
        expect(shown(option, state(basic))).toBe(true);
    },
  );
});

describe("eval create name scope with showUnreleased on (unreleased parts shown)", () => {
  it("shows the create-name option and the bundle's options without a claim", () => {
    setLaunchOverrideForTest({ showUnreleased: true });
    for (const basic of [false, true]) {
      const hidden = [...NAME_OPTIONS, ...REST].filter(
        (option) => !shown(option, state(basic)),
      );
      expect(hidden, `experimentsBasic=${basic}`).toEqual([]);
    }
  });
});
