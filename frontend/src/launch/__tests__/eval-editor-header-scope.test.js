import { afterEach, describe, expect, it } from "vitest";
import inventory from "../__fixtures__/inventory-classes.json";
import laneAdditions from "../__fixtures__/registry-lane-additions-705.json";
import { SURFACE_BY_ID, surfacesOfOption } from "../launchSurfaces";
import { setLaunchOverrideForTest, surfaceShownIn } from "../launchSwitch";

// The evaluation editor's header, naming the saved version being configured,
// is its own shown surface. The other eval editor and create options stay
// on the bundle and this claim never reveals them.

const HEADER = "evals.editorHeader";
const BUNDLE = "evals.extras";
const HEADER_OPTIONS = ["editor:header"];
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

describe("eval editor header scope", () => {
  it("gives the editor header its own shown surface", () => {
    expect(SURFACE_BY_ID[HEADER]).toMatchObject({
      ships: "shown",
      madeRealBy: "EVAL",
      options: HEADER_OPTIONS,
    });
    expect(SURFACE_BY_ID[HEADER].parent).toBeUndefined();
    expect(SURFACE_BY_ID[HEADER].experiments).toBeUndefined();
    expect(SURFACE_BY_ID[BUNDLE].options).toEqual(REST);
    expect(surfacesOfOption("editor:header").map((s) => s.id)).toEqual([
      HEADER,
    ]);
    expect(laneAdditions).toContainEqual({
      id: HEADER,
      slot: "EVAL",
      ships: "shown",
      splitFrom: BUNDLE,
      options: HEADER_OPTIONS,
    });
  });

  it("names the editor header, the version it shows and unsaved edits", () => {
    const { label, gate, why } = SURFACE_BY_ID[HEADER];
    expect(label).toMatch(/header/i);
    expect(gate).toContain("EvalPickerConfigFull");
    expect(gate).toContain("VersionBadge");
    expect(why).toMatch(/current version/);
    expect(why).toMatch(/Edited/);
  });

  it.each([false, true])(
    "the header claim reveals nothing beyond the editor header (experimentsBasic=%s)",
    (basic) => {
      switchOff();
      const revealed = Object.keys(inventory.classes).filter(
        (option) =>
          !shown(option, state(basic)) && shown(option, state(basic, [HEADER])),
      );
      // Shown already, so the claim has nothing left to reveal.
      expect(revealed).toEqual([]);
      for (const option of HEADER_OPTIONS)
        expect(shown(option, state(basic))).toBe(true);
      for (const option of REST)
        expect(shown(option, state(basic, [HEADER]))).toBe(false);
    },
  );

  it.each([false, true])(
    "without the claim the editor header shows without the claim (experimentsBasic=%s)",
    (basic) => {
      switchOff();
      for (const option of HEADER_OPTIONS)
        expect(shown(option, state(basic))).toBe(true);
    },
  );
});

describe("eval editor header scope with showUnreleased on (unreleased parts shown)", () => {
  it("shows the editor header and the bundle's options without a claim", () => {
    setLaunchOverrideForTest({ showUnreleased: true });
    for (const basic of [false, true]) {
      const hidden = [...HEADER_OPTIONS, ...REST].filter(
        (option) => !shown(option, state(basic)),
      );
      expect(hidden, `experimentsBasic=${basic}`).toEqual([]);
    }
  });
});
