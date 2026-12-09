import { afterEach, describe, expect, it } from "vitest";
import inventory from "../__fixtures__/inventory-classes.json";
import laneAdditions from "../__fixtures__/registry-lane-additions-705.json";
import { SURFACE_BY_ID, surfacesOfOption } from "../launchSurfaces";
import { setLaunchOverrideForTest, surfaceShownIn } from "../launchSwitch";
import { madeRealSurfaceIds } from "../madeReal";

const PAGE = "shell.notFound.page";
const BUNDLE = "shell.notFound";
// The experiment page hosts experiment-detail/ExperimentNotFound.jsx.
// J09 REVISED: the existing not-found page follows the restored classic route.
const EXPERIMENT_HOST = "exp.classic";
const REST = [
  "header:moved-banner",
  "url:owned-elsewhere",
  "url:pages",
  "url:grid-filters",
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

describe("not-found page scope", () => {
  it("gives the not-found state its own shown surface", () => {
    expect(SURFACE_BY_ID[PAGE]).toMatchObject({
      ships: "shown",
      madeRealBy: "EVAL",
      options: ["state:not-found"],
    });
    expect(SURFACE_BY_ID[PAGE].parent).toBeUndefined();
    expect(SURFACE_BY_ID[PAGE].experiments).toBeUndefined();
    expect(SURFACE_BY_ID[BUNDLE].options).toEqual(REST);
    expect(surfacesOfOption("state:not-found").map((s) => s.id)).toEqual([
      PAGE,
    ]);
    expect(laneAdditions).toContainEqual({
      id: PAGE,
      slot: "EVAL",
      ships: "shown",
      splitFrom: BUNDLE,
      options: ["state:not-found"],
    });
  });

  it("describes only the dataset page; the experiment page stays with its host", () => {
    const { label, gate, why } = SURFACE_BY_ID[PAGE];
    expect(label).toMatch(/\bdataset\b/);
    expect(label).not.toMatch(/experiment/i);
    expect(gate).toMatch(
      /DataTab\/DatasetNotFound\.jsx renders in every build/,
    );
    expect(gate).not.toMatch(/ExperimentNotFound\.jsx[^.]* in every build/);
    expect(gate).toContain(
      `ExperimentNotFound.jsx renders only on ${EXPERIMENT_HOST} routes`,
    );
    expect(why).not.toMatch(/where experiments show/);
    expect(why).toContain(EXPERIMENT_HOST);
    expect(SURFACE_BY_ID[EXPERIMENT_HOST].ships).toBe("shown");
    for (const basic of [false, true])
      expect(surfaceShownIn(EXPERIMENT_HOST, state(basic, [PAGE]))).toBe(
        surfaceShownIn(EXPERIMENT_HOST, state(basic)),
      );
    expect(surfaceShownIn(EXPERIMENT_HOST, state(false, [PAGE]))).toBe(true);
  });

  it.each([false, true])(
    "the page claim reveals nothing beyond the not-found state (experimentsBasic=%s)",
    (basic) => {
      switchOff();
      const revealed = Object.keys(inventory.classes).filter(
        (option) =>
          !shown(option, state(basic)) && shown(option, state(basic, [PAGE])),
      );
      // Shown already, so the claim has nothing left to reveal.
      expect(revealed).toEqual([]);
      expect(shown("state:not-found", state(basic))).toBe(true);
      for (const option of REST)
        expect(shown(option, state(basic, [PAGE]))).toBe(true);
    },
  );

  it.each([false, true])(
    "without a page claim, sibling claims leave the page and bundle shown (experimentsBasic=%s)",
    (basic) => {
      switchOff();
      // Simulate OFF independently of either later flag-only ON commit.
      const claims = [...madeRealSurfaceIds()].filter(
        (id) => id !== PAGE && id !== "palette.glossary",
      );
      const live = state(basic, claims);
      expect(surfaceShownIn(PAGE, live)).toBe(true);
      expect(surfaceShownIn(BUNDLE, live)).toBe(true);
      expect(shown("state:not-found", live)).toBe(true);
      for (const option of REST) expect(shown(option, live)).toBe(true);
    },
  );
});

// The release as shipped: the switch stays on, so the not-found page, its
// bundle and their options show without a claim, flag OFF and ON. A gate
// check only; it checks no words.
describe("not-found page scope as shipped (unreleased parts shown)", () => {
  it("shows the page, the bundle and their options without a claim", () => {
    for (const basic of [false, true]) {
      const none = state(basic);
      const hidden = [PAGE, BUNDLE].filter((id) => !surfaceShownIn(id, none));
      for (const option of ["state:not-found", ...REST])
        if (!shown(option, none)) hidden.push(option);
      expect(hidden, `experimentsBasic=${basic}`).toEqual([]);
    }
  });
});
