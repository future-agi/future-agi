// DSX launch integration (the capability contract; inventory create:drawer,
// create:blank-grid, create:task-suite, create:from-production): the New
// dataset drawer of a launch build offers only the doors dev serves.
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it } from "vitest";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { launchRedirect } from "src/launch/launchRoutes";
import {
  IMPORT_OPTIONS,
  createDoorShown,
  offeredImportOptions,
} from "../importOptions";

const here = dirname(fileURLToPath(import.meta.url));
const src = (f) => readFileSync(join(here, "..", f), "utf8");
const ids = () => offeredImportOptions().map((o) => o.id);

describe("New dataset doors", () => {
  afterEach(() => setLaunchOverrideForTest(null));

  // The DSX J09 feature-age ruling restores the pre-existing HF (disabled) and
  // manual-grid doors. From production traces opens the sheet the dashboard
  // layout mounts, so it needs no claim.
  it("a launch build offers the HF, manual-grid and from-production doors", () => {
    setLaunchOverrideForTest({
      showUnreleased: false,
      launch: true,
      experimentsBasic: false,
      madeReal: [],
    });
    expect(ids()).toEqual([
      "addSdk",
      "uploadFile",
      "fromProduction",
      "manuallyCreateDataset",
      "addFromExistingDataset",
      "taskSuite",
      "importFromHuggingface",
      "createSyntheticData",
    ]);
    expect(createDoorShown("importFromHuggingface")).toBe(true);
    expect(createDoorShown("taskSuite")).toBe(true);
    expect(createDoorShown("fromProduction")).toBe(true);
    expect(createDoorShown("manuallyCreateDataset")).toBe(true);
  });

  it("the release as shipped offers from-production", () => {
    setLaunchOverrideForTest({ launch: true });
    expect(createDoorShown("fromProduction")).toBe(true);
    expect(ids()).toContain("fromProduction");
  });

  it("experimentsBasic ON changes nothing here", () => {
    setLaunchOverrideForTest({
      showUnreleased: false,
      launch: true,
      experimentsBasic: true,
      madeReal: [],
    });
    expect(ids()).toContain("manuallyCreateDataset");
    expect(ids()).toContain("taskSuite");
    expect(ids()).toContain("fromProduction");
    expect(ids()).toContain("importFromHuggingface");
  });

  it("the Hugging Face page remains reachable in a launch build", () => {
    setLaunchOverrideForTest({
      showUnreleased: false,
      launch: true,
      experimentsBasic: false,
      madeReal: [],
    });
    for (const pathname of [
      "/dashboard/huggingface",
      "/dashboard/huggingface/",
    ])
      expect(launchRedirect({ pathname, search: "" }), pathname).toBeNull();
    setLaunchOverrideForTest({
      showUnreleased: false,
      launch: false,
      experimentsBasic: false,
    });
    expect(
      launchRedirect({ pathname: "/dashboard/huggingface", search: "" }),
    ).toBeNull();
  });

  it("an L5 hf.create claim brings the door and the page back", () => {
    setLaunchOverrideForTest({
      showUnreleased: false,
      launch: true,
      experimentsBasic: false,
      madeReal: ["hf.create"],
    });
    expect(ids()).toContain("importFromHuggingface");
    expect(
      launchRedirect({ pathname: "/dashboard/huggingface", search: "" }),
    ).toBeNull();
  });

  it("prototype builds and tests keep every door", () => {
    setLaunchOverrideForTest({
      showUnreleased: false,
      launch: false,
      experimentsBasic: false,
    });
    expect(ids()).toEqual(IMPORT_OPTIONS.map((o) => o.id));
  });

  it("the drawer renders and opens only offered doors; the list's doors agree", () => {
    const drawer = src("AddDatasetDrawer/AddDatasetDrawer.jsx");
    expect(drawer).toMatch(
      /const importOptions = offeredImportOptions\(huggingFaceCapability\);/,
    );
    expect(drawer).toMatch(/const filteredOptions = importOptions\.filter\(/);
    expect(drawer).toMatch(
      /\(option\) => !syntheticLocked \|\| option\.id !== "createSyntheticData"/,
    );
    expect(drawer).toMatch(/filteredOptions\.map\(\(option\)/);
    expect(drawer).toMatch(
      /if \(!OFFERED\.has\(id\) \|\| !createDoorShown\(id\)\) return;/,
    );
    const list = src("DevelopView.jsx");
    expect(list).toMatch(
      /canCreate &&\s*createDoorShown\("manuallyCreateDataset"\)/,
    );
  });
});
