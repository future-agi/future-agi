import { afterEach, describe, expect, it } from "vitest";
import inventory from "../__fixtures__/inventory-classes.json";
import { SURFACE_BY_ID, surfacesOfOption } from "../launchSurfaces";
import { MADE_REAL } from "../madeReal";
import { setLaunchOverrideForTest, surfaceShownIn } from "../launchSwitch";

// The dataset eval list's version notice is the drawer's own option. The New
// experiment wizard's eval card chips are a separate shown surface, so a
// claim on the notice never shows the chips.

const NOTICE = "dataset.evalVersionNotice";
const CHIPS = "exp.new.evalCardChips";
const DRAWER_OPTION = "ver:saved-list-notice";
const launch = (experimentsBasic, ids) => ({
  launch: true,
  experimentsBasic,
  madeReal: new Set(ids),
});
const optionHidden = (option, state) =>
  surfacesOfOption(option).some((s) => !surfaceShownIn(s.id, state));
const hiddenOptions = (state) =>
  new Set(Object.keys(inventory.classes).filter((o) => optionHidden(o, state)));

afterEach(() => setLaunchOverrideForTest(null));
// The switch ships on, so every surface shows (the last block below). The
// cases that pin what the launch gates hide turn it off in the override
// first, so the gates decide as they do with the switch off.
const switchOff = () => setLaunchOverrideForTest({ showUnreleased: false });

describe("eval version notice scope", () => {
  it("maps the notice surface to the drawer list option only", () => {
    expect(SURFACE_BY_ID[NOTICE].options).toEqual([DRAWER_OPTION]);
    const hosts = surfacesOfOption(DRAWER_OPTION).map((s) => s.id);
    expect(hosts).toContain(NOTICE);
    expect(hosts).not.toContain(CHIPS);
  });

  it("puts the wizard card chips under their own shown wizard surface", () => {
    expect(SURFACE_BY_ID[CHIPS]).toMatchObject({
      ships: "shown",
      parent: "exp.new",
      experiments: true,
      madeRealBy: "EVAL",
      options: ["wiz:card-chips"],
    });
    expect(
      surfacesOfOption("wiz:card-chips")
        .map((s) => s.id)
        .sort(),
    ).toEqual(["exp.new", CHIPS]);
  });

  it.each([false, true])(
    "a notice claim reveals no inventory option beyond the drawer notice (experimentsBasic=%s)",
    (basic) => {
      switchOff();
      const before = hiddenOptions(launch(basic, []));
      const after = hiddenOptions(launch(basic, [NOTICE]));
      const revealed = [...before].filter(
        (o) => !after.has(o) && o !== DRAWER_OPTION,
      );
      expect(revealed).toEqual([]);
      // The chips need the experiments flag, never the notice claim.
      expect(optionHidden("wiz:card-chips", launch(basic, [NOTICE]))).toBe(
        !basic,
      );
    },
  );

  it.each([false, true])(
    "a notice claim shows the notice and leaves the chips to the experiments flag (experimentsBasic=%s)",
    (basic) => {
      switchOff();
      const state = launch(basic, [NOTICE]);
      expect(surfaceShownIn(NOTICE, state)).toBe(true);
      expect(surfaceShownIn(CHIPS, state)).toBe(basic);
    },
  );

  it("shows the chips with experimentsBasic and no claim", () => {
    switchOff();
    expect(surfaceShownIn(CHIPS, launch(true, [CHIPS]))).toBe(true);
    expect(surfaceShownIn(CHIPS, launch(false, [CHIPS]))).toBe(false);
    expect(surfaceShownIn(CHIPS, launch(true, []))).toBe(true);
    expect(surfaceShownIn(CHIPS, launch(false, []))).toBe(false);
    expect(surfaceShownIn(NOTICE, launch(true, [CHIPS]))).toBe(true);
    expect(surfaceShownIn(CHIPS, { launch: false })).toBe(true);
  });

  it("claims the notice and chips independently in their evaluation slot", () => {
    expect(MADE_REAL.EVAL).toContain(NOTICE);
    expect(MADE_REAL.EVAL).toContain(CHIPS);
  });
});

describe("eval version notice scope with showUnreleased on (unreleased parts shown)", () => {
  it("shows the notice, the chips and every inventory option but those that wait for a claim", () => {
    setLaunchOverrideForTest({ showUnreleased: true });
    // A surface the server can't back yet stays out whatever the switch says.
    const waitsForClaim = (option) =>
      surfacesOfOption(option).some((s) => s.requiresClaim);
    for (const basic of [false, true]) {
      const state = launch(basic, []);
      expect(surfaceShownIn(NOTICE, state), `basic=${basic}`).toBe(true);
      expect(surfaceShownIn(CHIPS, state), `basic=${basic}`).toBe(true);
      expect(
        [...hiddenOptions(state)].filter((o) => !waitsForClaim(o)),
        `basic=${basic}`,
      ).toEqual([]);
    }
  });
});
