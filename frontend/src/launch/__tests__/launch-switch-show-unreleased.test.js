// The show-unreleased switch is read through the tests-only launch override,
// so a test can pin both states: the shipped one (every registered surface
// shows) and the one where the launch gates decide.
import { afterEach, describe, expect, it } from "vitest";
import {
  SHOW_UNRELEASED_PARTS,
  hiddenSurfaceIds,
  isSurfaceShown,
  setLaunchOverrideForTest,
} from "../launchSwitch";

afterEach(() => {
  setLaunchOverrideForTest(null);
});

describe("show-unreleased switch", () => {
  it("ships off, hiding unbacked surfaces while judge improvement shows through its shipped claim", () => {
    expect(SHOW_UNRELEASED_PARTS).toBe(false);
    setLaunchOverrideForTest({ launch: true });
    expect(isSurfaceShown("exp.new")).toBe(true);
    expect(isSurfaceShown("exp.new.kindMenu")).toBe(true);
    expect(isSurfaceShown("evals.agreementTools")).toBe(true);
    expect(hiddenSurfaceIds().sort()).toEqual([
      "dataset.filtersSystem.expressions",
      "dataset.filtersSystem.pills",
      "dataset.fromProduction",
      "dataset.splits",
      "errors.requestId",
      "evals.extras",
      "evals.remote",
      "exp.new.splitScope",
      "falcon.protoChip",
      "list.organize.agents",
      "list.organize.metadata",
      "list.organize.star",
      "models.decision",
      "shell.protoOnly",
    ]);
  });

  it("with showUnreleased on, shows experiment tools while agreement awaits a claim", () => {
    setLaunchOverrideForTest({
      launch: true,
      showUnreleased: true,
      experimentsBasic: false,
      madeReal: [],
    });
    expect(isSurfaceShown("exp.new")).toBe(true);
    expect(isSurfaceShown("exp.new.kindMenu")).toBe(true);
    expect(isSurfaceShown("exp.results.ciComment")).toBe(true);
    expect(hiddenSurfaceIds()).toEqual([
      "list.organize.star",
      "list.organize.metadata",
      "list.organize.agents",
      "dataset.splits",
      "dataset.filtersSystem.pills",
      "dataset.filtersSystem.expressions",
      "dataset.fromProduction",
      "exp.new.splitScope",
      "evals.agreementTools",
    ]);
  });

  it("with showUnreleased off, the launch gates decide", () => {
    setLaunchOverrideForTest({
      launch: true,
      experimentsBasic: false,
      madeReal: [],
      showUnreleased: false,
    });
    expect(isSurfaceShown("exp.new")).toBe(false);
    expect(isSurfaceShown("exp.new.kindMenu")).toBe(false);
    expect(hiddenSurfaceIds()).toContain("exp.new.kindMenu");

    setLaunchOverrideForTest({
      launch: true,
      experimentsBasic: true,
      madeReal: ["exp.new.kindMenu"],
      showUnreleased: false,
    });
    expect(isSurfaceShown("exp.new")).toBe(true);
    expect(isSurfaceShown("exp.new.kindMenu")).toBe(true);
  });

  it("non-launch builds also require the improvement claim", () => {
    setLaunchOverrideForTest({ launch: false, showUnreleased: false });
    expect(isSurfaceShown("exp.new.kindMenu")).toBe(true);
    expect(hiddenSurfaceIds()).toEqual([]);
    setLaunchOverrideForTest({
      launch: false,
      showUnreleased: false,
      madeReal: [],
    });
    expect(hiddenSurfaceIds()).toEqual(["evals.agreementTools"]);
  });

  it("clearing the override returns to the shipped state", () => {
    setLaunchOverrideForTest({ launch: true, showUnreleased: false });
    setLaunchOverrideForTest(null);
    expect(isSurfaceShown("exp.new.kindMenu")).toBe(true);
  });
});
