import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  addRowsTilesIn,
  rowTabShownIn,
  setLaunchOverrideForTest,
} from "../launchSwitch";
import { sanitizeLaunchSearch } from "../launchSearch";
import { commentDeepLink } from "src/sections/common/Collab/commentModel";
import { WIZARD_SETTING_SURFACE, wizardSettingShown } from "../wizardSettings";
import {
  ADD_ROWS_TILE_SURFACE,
  EXPERIMENT_TAB_SURFACES,
  LAUNCH_SURFACES,
  ROW_TAB_SURFACES,
} from "../launchSurfaces";
import { datasetCaps } from "src/sections/develop/realBackendCaps";
import { offeredOrganizeItems } from "src/sections/develop/organize/organizeItems";
import { createDoorShown } from "src/sections/develop/importOptions";
import { HELD_749, SHIPPED_SHOWN, shippedShownOn } from "./registryClaims";
import splits from "../__fixtures__/registry-splits-705.json";
import resultsBase from "../__fixtures__/registry-results-base-705.json";
import {
  literalSurfaceReads,
  resolveWiringSites,
} from "./registryWiringAdditions";
import { resolveCapOwners } from "./registryCapOwners";
import {
  P0_SETTING_OWNERS,
  resolveSettingOwners,
  settingClaimDrift,
  settingMoves,
} from "./registrySettingOwners";

// Launch-build tests run with the show-unreleased switch off, in the override
// (launchSwitch reads it) and in the export the product modules read.
const unreleased = vi.hoisted(() => ({ shown: false }));
vi.mock("../launchSwitch", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    get SHOW_UNRELEASED_PARTS() {
      return unreleased.shown;
    },
  };
});

const read = (file) =>
  readFileSync(resolve(process.cwd(), "src", file), "utf8");
// These consumers now implement the required result gates. Keep the original
// byte pins for every unmigrated consumer; exercise request/mount behavior in
// experiment-detail's trace-launch-gates and eval-version-launch-gates tests.
const implementedResultGates = {
  "sections/experiment-detail/ExperimentBar.jsx": "exp.results.traces",
  "sections/experiment-detail/results/headers/ResultGroupHeader.jsx":
    "exp.results.evalVersionImpact",
  "sections/experiment-detail/results/headers/useEvalVersionDoor.jsx":
    "exp.results.evalVersionImpact",
  "sections/common/Analysis/workbench/workbenchModel.js": "exp.results.bestOf",
};

describe("claimed result gate wiring", () => {
  it.each(Object.entries(implementedResultGates))(
    "wires the registered result gate in %s",
    (file, id) => {
      expect(read(file)).toContain(`claimedResultSurfaceShown("${id}")`);
    },
  );
});

const row = "sections/develop-detail/DataTab/DatapointDrawerV2/";
const bar = "sections/develop-detail/DevelopBarRightSection/";
const retired = Object.entries(splits)
  .filter(([id, children]) => !children.includes(id))
  .map(([id]) => id);
const claimed = (id) => ({
  launch: true,
  showUnreleased: false,
  experimentsBasic: true,
  madeReal: new Set(id ? [id] : []),
});
// With showUnreleased forced on: the same claim with the show-unreleased switch
// enabled. A test using it also sets unreleased.shown.
const shipped = (id) => ({
  launch: true,
  showUnreleased: true,
  experimentsBasic: true,
  madeReal: new Set(id ? [id] : []),
});
afterEach(() => setLaunchOverrideForTest(null));

// Each literal read in the migrated files is pinned, including repetitions.
// A misplaced copy/paste gate changes this map, not merely registry coverage.
const sites = [
  [
    "sections/develop-detail/DataTab/DataGrid/gridContextMenu.js",
    [
      "dataset.collab.comments",
      "dataset.collab.translate",
      "dataset.collab.assignments",
      "dataset.splits",
    ],
  ],
  [
    row + "RowFieldsTab.jsx",
    ["dataset.collab.comments", "dataset.collab.translate"],
  ],
  [
    row + "RowViewHeader.jsx",
    [
      "dataset.splits",
      "dataset.collab.comments",
      "dataset.collab.assignments",
      "dataset.versions",
    ],
  ],
  [
    row + "RowView.jsx",
    [
      "dataset.rowExtras.runs",
      "dataset.collab.comments",
      "dataset.versions",
      "dataset.rowExtras.activity",
      "dataset.versions",
      "exp.new.scope",
    ],
  ],
  [
    row + "RowActivityTab.jsx",
    ["dataset.rowExtras.activity", "dataset.collab.comments"],
  ],
  [row + "RowViewBody.jsx", ["exp.new.scope"]],
  [
    bar + "DevelopBarLeftSection.jsx",
    // The expression filter is now the Filter panel's Expression mode: its
    // read moved to DevelopFilterBox.jsx, pinned in the wiring additions.
    ["dataset.filtersSystem.pills"],
  ],
  [
    bar + "DevelopDataRightSection.jsx",
    ["dataset.schema", "dataset.savedViews"],
  ],
  [
    "sections/develop/AddRowDrawer/ExistingDatasetModal.jsx",
    ["dataset.imports.sources"],
  ],
  [
    "sections/common/RunSources/RunOnRowsButton.jsx",
    ["exp.new", "exp.new.scope"],
  ],
  [
    "sections/develop-detail/Experiment/costEstimateModel.js",
    ["exp.new.runSettings"],
  ],
  [
    "sections/common/Collab/RowCollabPills.jsx",
    ["dataset.collab.comments", "dataset.collab.assignments"],
  ],
  [
    "sections/develop/AddDatasetDrawer/uploadBody.js",
    ["dataset.imports.columnRoles", "dataset.imports.transforms"],
  ],
  ["sections/develop-detail/AddColumn/rerunScope.js", []],
  [
    "sections/develop-detail/DevelopBar/DatasetHeaderBar.jsx",
    [
      "dataset.settings",
      "dataset.share",
      "dataset.audit",
      "dataset.fromProduction",
      "dataset.share",
      "dataset.audit",
      "dataset.versions",
      "dataset.imports.sources",
      "dataset.imports.sources",
    ],
  ],
  [
    "sections/develop/importOptions.js",
    // Hugging Face import now follows the server capability, not a surface.
    ["dataset.fromProduction", "dataset.imports.blankGrid"],
  ],
  [
    "sections/common/EvaluationDrawer/SavedEvalsList.jsx",
    [
      "dataset.evalVersionNotice",
      "dataset.evalScoring",
      "dataset.experimentDefaults",
    ],
  ],
  [
    "sections/develop-detail/Experiment/StepperComponentExperiment/ReviewStep.jsx",
    [
      "exp.new.runSettings",
      "exp.new.runSettings",
      "exp.new.runSettings",
      "exp.new.scope",
      "exp.new.runSettings",
      "exp.new.record",
      "dataset.versions",
    ],
  ],
];

describe("P0 gate consumers", () => {
  it.each(resolveWiringSites(sites))(
    "pins every literal surface read in %s",
    (file, expected) => {
      const source = read(file);
      expect(literalSurfaceReads(source), file).toEqual(expected);
      for (const id of retired) expect(source).not.toContain(`"${id}"`);
    },
  );

  it("uses the correct feature for each wizard setting and import tile", () => {
    // The P0 pins. A settingOwner entry may re-point an owner (resolved
    // below), never relax these.
    expect(P0_SETTING_OWNERS.WIZARD_SETTING_SURFACE).toEqual({
      description: "exp.rename",
      moreSettings: "exp.new.record",
      rowLimits: "exp.new.scope",
      sample: "exp.new.scope",
      theseRows: "exp.new.scope",
      version: "dataset.versions",
      splits: "dataset.splits",
    });
    expect(P0_SETTING_OWNERS.ADD_ROWS_TILE_SURFACE.generateRows).toBe(
      "dataset.imports.generateRowsTile",
    );
    const owners = resolveSettingOwners();
    expect(WIZARD_SETTING_SURFACE).toEqual(owners.WIZARD_SETTING_SURFACE);
    for (const id of new Set(Object.values(WIZARD_SETTING_SURFACE))) {
      setLaunchOverrideForTest(claimed(id));
      // Owner order: an owner in the shipped-shown set needs no claim.
      for (const [setting, owner] of Object.entries(WIZARD_SETTING_SURFACE))
        expect(wizardSettingShown(setting), setting).toBe(
          SHIPPED_SHOWN.has(owner) || (owner === id && !HELD_749.has(owner)),
        );
    }
    const tiles = new Set([
      "generateRows",
      ...settingMoves(owners)
        .filter(({ map }) => map === "ADD_ROWS_TILE_SURFACE")
        .map(({ key }) => key),
    ]);
    for (const tile of tiles)
      expect(ADD_ROWS_TILE_SURFACE[tile], tile).toBe(
        owners.ADD_ROWS_TILE_SURFACE[tile],
      );
    setLaunchOverrideForTest(claimed("dataset.imports.sources"));
    // DSX J09: pre-existing blank grids need no claim.
    expect(createDoorShown("manuallyCreateDataset")).toBe(true);
    setLaunchOverrideForTest(claimed("dataset.imports.blankGrid"));
    expect(createDoorShown("manuallyCreateDataset")).toBe(true);
  });

  it("shows a moved setting or tile only under its new owner's claim", () => {
    // Literal pins, flag OFF and ON, for each settingOwner move: hidden with
    // no claim, shown by the new owner's claim alone, hidden under every
    // other single claim (its P0 owner's included).
    const owners = resolveSettingOwners();
    const ids = new Set([
      ...LAUNCH_SURFACES.map((surface) => surface.id),
      ...Object.values(owners).flatMap((keys) => Object.values(keys)),
    ]);
    const shownUnder = (map, key, state) => {
      // The helper's state leaves the switch out. Turn it off here, in the
      // override and in the state the tile gate reads.
      const off = { ...state, showUnreleased: false };
      setLaunchOverrideForTest(off);
      return map === "WIZARD_SETTING_SURFACE"
        ? wizardSettingShown(key)
        : addRowsTilesIn([{ id: key }], off).length === 1;
    };
    // Every moved owner ships shown, so each setting follows its owner's
    // shipping (parent and experiments flag) under every claim or none, and
    // the drift against the claim-only rule is exactly those states.
    const moves = settingMoves(owners);
    expect(moves.length).toBeGreaterThan(0);
    expect(settingClaimDrift(moves, [...ids], shownUnder)).toEqual(
      [false, true].flatMap((experimentsBasic) =>
        [null, ...ids].flatMap((claim) =>
          moves
            .filter(({ to }) => {
              const actual =
                shippedShownOn(to, experimentsBasic) ||
                (claim === to && !HELD_749.has(to));
              return actual !== (claim === to);
            })
            .map(({ map, key, to }) => ({
              map,
              key,
              claim,
              experimentsBasic,
              actual:
                shippedShownOn(to, experimentsBasic) ||
                (claim === to && !HELD_749.has(to)),
            })),
        ),
      ),
    );
  });

  it("keeps list folder, star, query, metadata and agent claims independent", () => {
    // Literal pins, flag OFF and ON: each cap is hidden with no claim, shown
    // by its owner's claim alone and hidden under every other single claim.
    // A capOwner entry may re-point the owner, never relax these pins.
    const owners = resolveCapOwners();
    const ids = new Set([
      ...LAUNCH_SURFACES.map((surface) => surface.id),
      ...Object.values(owners),
    ]);
    for (const basic of [false, true]) {
      const only = (id) => ({
        launch: true,
        showUnreleased: false,
        experimentsBasic: basic,
        madeReal: new Set(id ? [id] : []),
      });
      setLaunchOverrideForTest(only(null));
      const unclaimed = datasetCaps(true);
      // Owner order: every list owner ships shown, so no claim is needed.
      for (const [key, owner] of Object.entries(owners))
        expect(unclaimed[key], `unclaimed basic=${basic} ${key}`).toBe(
          shippedShownOn(owner, basic),
        );
      for (const id of ids) {
        setLaunchOverrideForTest(only(id));
        const caps = datasetCaps(true);
        for (const [key, owner] of Object.entries(owners))
          expect(caps[key], `${id} basic=${basic} ${key}`).toBe(
            shippedShownOn(owner, basic) ||
              (id === owner && !HELD_749.has(owner)),
          );
      }
    }
    const itemOf = {
      folders: "folder",
      metadata: "metadata",
      agents: "agents",
    };
    for (const part of ["folders", "star", "query", "metadata", "agents"]) {
      setLaunchOverrideForTest(claimed(`list.organize.${part}`));
      // Every Organize part ships shown: a claim changes nothing, and
      // folders, metadata and agents are the offered items (star and query
      // are not items).
      const kinds = offeredOrganizeItems().map((item) => item.kind);
      expect(kinds).toEqual(["metadata", "folder", "agents"]);
      if (itemOf[part]) expect(kinds).toContain(itemOf[part]);
    }
  });

  it("maps row tabs independently and never enables the prototype Task tab", () => {
    expect(ROW_TAB_SURFACES).toEqual({
      runs: "dataset.rowExtras.runs",
      activity: "dataset.rowTab.activity",
      conversation: "dataset.rowExtras.conversation",
      trajectory: "dataset.rowExtras.conversation",
      task: "shell.protoOnly",
    });
    // claim -> the row tabs it shows (Activity: comments or the history).
    const shows = {
      "dataset.rowExtras.runs": ["runs"],
      "dataset.rowExtras.activity": ["activity"],
      "dataset.collab.comments": ["activity"],
      "dataset.rowExtras.conversation": ["conversation", "trajectory"],
    };
    for (const [id, tabs] of Object.entries(shows)) {
      const state = claimed(id);
      // The gate reads the switch from the override, so set it as well.
      setLaunchOverrideForTest(state);
      // The row tabs ship shown (the Activity host follows its parts);
      // only the prototype Task tab stays hidden.
      for (const tab of Object.keys(ROW_TAB_SURFACES))
        expect(rowTabShownIn(tab, state), `${id} ${tab}`).toBe(
          tabs.includes(tab) || shippedShownOn(ROW_TAB_SURFACES[tab], true),
        );
      for (const tab of ["row", "raw", "annotations"])
        expect(rowTabShownIn(tab, state)).toBe(true);
    }
    const source = read(row + "RowView.jsx");
    expect(source).toContain("isRowTabShown(url.rowTab)");
    expect(source).toMatch(/\.filter\(\(t\) => isRowTabShown\(t\.value\)\)/);
  });

  it("reserves separate Results tab identifiers for future gates", () => {
    expect(EXPERIMENT_TAB_SURFACES).toEqual({
      data: "exp.results.matrix",
      matrix: "exp.results.matrix",
      paths: "exp.results.paths",
      summary: "exp.results.summary",
      traces: "exp.results.traces",
    });
  });

  it.each(
    Object.entries(resultsBase.files).filter(
      ([file]) => !Object.hasOwn(implementedResultGates, file),
    ),
  )("preserves base Results consumer bytes in %s", (file, digest) => {
    expect(
      `sha256:${createHash("sha256").update(read(file)).digest("hex")}`,
    ).toBe(digest);
  });

  it("opens the Activity tab for comments and the activity history under any single claim", () => {
    const page = "/dashboard/develop/9f0c2d1e-1111-4a2b-9c3d-000000000001";
    // Every comment door (row pill, grid cell, field menu) goes through
    // commentDeepLink: rowTab=activity&ract=comments&rcs=open&rcompose=…
    const door = commentDeepLink(new URLSearchParams("tab=data"), "r1", 7);
    door.set("ranchor", "field:c1");
    const kept = (ids) => {
      const state = { ...claimed(), madeReal: new Set(ids) };
      // The sanitizer's gate reads the switch from the override.
      setLaunchOverrideForTest(state);
      const { search } = sanitizeLaunchSearch(`?${door}`, page, state);
      return [...new URLSearchParams(search).keys()];
    };
    // Comments, the history and the host all ship shown: every key of the
    // comment link survives under any single claim or none.
    const all = ["tab", "row", "rowTab", "ract", "rcs", "rcompose", "ranchor"];
    expect(kept([])).toEqual(all);
    expect(kept(["dataset.collab.comments"])).toEqual(all);
    expect(kept(["dataset.rowExtras.activity"])).toEqual(all);
    expect(
      kept(["dataset.collab.comments", "dataset.rowExtras.activity"]),
    ).toEqual(all);
    // RowActivityTab gates its parts (history read by the history claim,
    // threads/composer by comments) and RowCollabPills keeps the hooks'
    // own guards: a hidden part only turns its read off.
    const tab = read(row + "RowActivityTab.jsx");
    expect(tab).toMatch(
      /useRowActivity\(\s*datasetId,\s*rowId,\s*historyShown \? \{\} : \{ enabled: false \},?\s*\)/,
    );
    expect(tab).toMatch(
      /commentsShown && commentsOffered && active !== "comments" && rowId && \(\s*<PinnedComposer/,
    );
    const pills = read("sections/common/Collab/RowCollabPills.jsx");
    expect(pills).toContain("...(commentsShown ? {} : { enabled: false })");
    expect(pills).toContain("assignmentsShown ? {} : { enabled: false }");
    expect(pills).not.toMatch(/enabled: (commentsShown|assignmentsShown)\b/);
  });

  it("pins the mixed review settings to scope, runSettings and record independently", () => {
    const source = read(
      "sections/develop-detail/Experiment/StepperComponentExperiment/ReviewStep.jsx",
    );
    for (const [variable, part] of [
      ["scopeShown", "scope"],
      ["runSettingsShown", "runSettings"],
      ["recordShown", "record"],
    ])
      expect(source).toContain(
        `const ${variable} = isSurfaceShown("exp.new.${part}")`,
      );
    expect(source).toMatch(
      /!isEditing && recordShown \?\s*\(?\s*<RecordToggle/,
    );
    expect(source).toContain(
      'const policyShown = scopeShown || values.errorPolicy === "exclude"',
    );
    expect(source).toMatch(/policyShown &&\s*\(?\s*<ErrorPolicySetting/);
    expect(source).not.toContain("exp.new.unhonoured");
  });
});

// The release as shipped: the switch stays on, in the override and in the
// export the product modules read, so every gate below reads shown whatever
// the claim. These are gate checks only; they do not render a part or check
// the words it shows.
describe("gate consumers as shipped (unreleased parts shown)", () => {
  beforeEach(() => {
    unreleased.shown = true;
  });
  afterEach(() => {
    unreleased.shown = false;
  });

  it("shows every wizard setting and Add rows tile under any single claim or none", () => {
    const owners = [null, ...new Set(Object.values(WIZARD_SETTING_SURFACE))];
    const tiles = Object.keys(ADD_ROWS_TILE_SURFACE).map((id) => ({ id }));
    for (const id of owners) {
      const state = shipped(id);
      setLaunchOverrideForTest(state);
      for (const setting of Object.keys(WIZARD_SETTING_SURFACE))
        expect(wizardSettingShown(setting), `${id} ${setting}`).toBe(true);
      expect(addRowsTilesIn(tiles, state), `${id}`).toEqual(tiles);
    }
    setLaunchOverrideForTest(shipped("dataset.imports.sources"));
    expect(createDoorShown("manuallyCreateDataset")).toBe(true);
    setLaunchOverrideForTest(shipped("dataset.imports.blankGrid"));
    expect(createDoorShown("manuallyCreateDataset")).toBe(true);
  });

  it("shows each moved setting or tile under every single claim or none", () => {
    // Flag OFF and ON, over the same claims the switch-off test uses.
    const owners = resolveSettingOwners();
    const moves = settingMoves(owners);
    expect(moves.length).toBeGreaterThan(0);
    const ids = new Set([
      ...LAUNCH_SURFACES.map((surface) => surface.id),
      ...Object.values(owners).flatMap((keys) => Object.values(keys)),
    ]);
    const hidden = [];
    for (const experimentsBasic of [false, true]) {
      for (const claim of [null, ...ids]) {
        const state = { ...shipped(claim), experimentsBasic };
        setLaunchOverrideForTest(state);
        for (const { map, key } of moves) {
          const shown =
            map === "WIZARD_SETTING_SURFACE"
              ? wizardSettingShown(key)
              : addRowsTilesIn([{ id: key }], state).length === 1;
          if (!shown) hidden.push({ map, key, claim, experimentsBasic });
        }
      }
    }
    expect(hidden).toEqual([]);
  });

  it("turns every list cap and Organize door on under any single claim or none", () => {
    const owners = resolveCapOwners();
    const ids = new Set([
      ...LAUNCH_SURFACES.map((surface) => surface.id),
      ...Object.values(owners),
    ]);
    for (const basic of [false, true]) {
      for (const id of [null, ...ids]) {
        setLaunchOverrideForTest({
          showUnreleased: false,
          ...shipped(id),
          experimentsBasic: basic,
        });
        const caps = datasetCaps(true);
        for (const key of Object.keys(owners))
          expect(caps[key], `${id} basic=${basic} ${key}`).toBe(true);
      }
    }
    for (const part of ["folders", "star", "query", "metadata", "agents"]) {
      setLaunchOverrideForTest(shipped(`list.organize.${part}`));
      expect(offeredOrganizeItems().map((item) => item.kind)).toEqual([
        "metadata",
        "folder",
        "agents",
      ]);
    }
  });

  it("shows every row tab under any claim, and the Row view still lists no Task tab", () => {
    const claims = [
      null,
      "dataset.rowExtras.runs",
      "dataset.rowExtras.activity",
      "dataset.collab.comments",
      "dataset.rowExtras.conversation",
    ];
    const tabs = [
      ...Object.keys(ROW_TAB_SURFACES),
      "row",
      "raw",
      "annotations",
    ];
    for (const id of claims) {
      const state = shipped(id);
      setLaunchOverrideForTest(state);
      for (const tab of tabs)
        expect(rowTabShownIn(tab, state), `${id} ${tab}`).toBe(true);
    }
    // The gate reads true for the prototype Task tab too. The Row view's tab
    // list has no Task entry and filters the tabs it has through the gate, so
    // Task is still never offered.
    const source = read(row + "RowView.jsx");
    expect(source).not.toMatch(/value: "task"/);
    expect(source).toMatch(/\.filter\(\(t\) => isRowTabShown\(t\.value\)\)/);
  });

  it("keeps every key of a comment link under any claim or none", () => {
    const page = "/dashboard/develop/9f0c2d1e-1111-4a2b-9c3d-000000000001";
    const door = commentDeepLink(new URLSearchParams("tab=data"), "r1", 7);
    door.set("ranchor", "field:c1");
    const all = ["tab", "row", "rowTab", "ract", "rcs", "rcompose", "ranchor"];
    for (const ids of [
      [],
      ["dataset.collab.comments"],
      ["dataset.rowExtras.activity"],
      ["dataset.collab.comments", "dataset.rowExtras.activity"],
    ]) {
      const state = { ...shipped(), madeReal: new Set(ids) };
      setLaunchOverrideForTest(state);
      const clean = sanitizeLaunchSearch(`?${door}`, page, state);
      expect(clean.changed, ids.join(",")).toBe(false);
      expect([...new URLSearchParams(clean.search).keys()]).toEqual(all);
    }
  });
});
