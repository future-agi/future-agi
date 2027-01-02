// L1 (the capability contract): what the Datasets list page offers on the real
// backend. A build that is not prototype mode (MODE production, as `yarn
// build` makes it) is the real set by default; the list's columns, its
// default sort and its row menu carry only what get-datasets and dev's
// writes serve.
import { afterEach, describe, expect, it, vi } from "vitest";

afterEach(() => {
  vi.doUnmock("src/utils/axios");
  vi.unstubAllEnvs();
  vi.resetModules();
});

/** Import a module as a non-prototype production build sees it. */
async function asProductionBuild(spec) {
  vi.resetModules();
  vi.stubEnv("MODE", "production");
  vi.stubEnv("VITE_ENVIRONMENT", "dev");
  vi.stubEnv("VITE_PROTOTYPE_MODE", "");
  return import(spec);
}

describe("L1 a production build is the real set by default", () => {
  it("with no surface claimed, switches every list extra and the versioned writes off", async () => {
    const caps = await asProductionBuild(
      "src/sections/develop/realBackendCaps",
    );
    const { setLaunchOverrideForTest } = await import(
      "src/launch/launchSwitch"
    );
    setLaunchOverrideForTest({ madeReal: [] });
    expect(caps.isRealBackend()).toBe(true);
    expect(caps.datasetCaps()).toMatchObject({
      listQuery: "w9-query",
      listFolders: true,
      listFilters: true,
      listGroupBy: true,
      listSavedViews: true,
      gridWrites: "classic",
      pendingChanges: false,
    });
    vi.resetModules();
    vi.doMock("src/utils/axios", async (importOriginal) => {
      const actual = await importOriginal();
      return {
        ...actual,
        endpoints: {
          ...actual.endpoints,
          develop: {
            ...actual.endpoints?.develop,
            w9: undefined,
          },
        },
      };
    });
    const fallbackCaps = await import("src/sections/develop/realBackendCaps");
    const { setLaunchOverrideForTest: setFallbackLaunch } = await import(
      "src/launch/launchSwitch"
    );
    setFallbackLaunch({ madeReal: [] });
    expect(fallbackCaps.datasetCaps()).toMatchObject({
      listQuery: "get-datasets",
      listFolders: false,
      listFilters: false,
      listGroupBy: false,
      listSavedViews: false,
    });
    setFallbackLaunch(null);
    expect(caps.gridWritesClassic()).toBe(true);
    setLaunchOverrideForTest(null);
  });

  it("stays the prototype set when prototype mode is on (local only)", async () => {
    vi.resetModules();
    vi.stubEnv("MODE", "development");
    vi.stubEnv("VITE_ENVIRONMENT", "local");
    vi.stubEnv("VITE_PROTOTYPE_MODE", "true");
    const caps = await import("src/sections/develop/realBackendCaps");
    expect(caps.isRealBackend()).toBe(false);
    expect(caps.datasetCaps().listQuery).toBe("w9-query");
  });

  it("opens the list newest first (get-datasets has no updated_at)", async () => {
    const list = await asProductionBuild("src/sections/develop/datasetList");
    expect(list.LIST_URL_DEFAULTS.sort).toBe("created_at:desc");
    expect(list.sortingFromParam(list.LIST_URL_DEFAULTS.sort)).toEqual([
      { id: "createdAt", desc: true },
    ]);
  });
});

describe("L1 the list's columns on the real backend", () => {
  it("lists the served columns, owner, source, updated and hidden org columns, with Name · Rows · Experiments · Owner · Updated · Created shown by default", async () => {
    const { datasetListCatalog } = await import(
      "src/sections/develop/datasetList"
    );
    const { setLaunchOverrideForTest } = await import(
      "src/launch/launchSwitch"
    );
    setLaunchOverrideForTest({
      showUnreleased: false,
      launch: true,
      madeReal: [],
    });
    const real = datasetListCatalog(["domain"], true);
    expect(real.map((c) => c.id)).toEqual([
      "name",
      "numberOfDatapoints",
      "numberOfExperiments",
      "owner",
      "updatedAt",
      "createdAt",
      "source",
      "numberOfOptimisations",
      "derivedDatasets",
      "folder",
      "agents",
      "metadata",
      "meta:domain",
    ]);
    expect(
      real.filter((c) => c.defaultVisible !== false).map((c) => c.id),
    ).toEqual([
      "name",
      "numberOfDatapoints",
      "numberOfExperiments",
      "owner",
      "updatedAt",
      "createdAt",
    ]);
    // The prototype catalog is unchanged: run columns, org and metadata.
    const proto = datasetListCatalog(["domain"], false).map((c) => c.id);
    for (const id of [
      "lastExperiment",
      "baseline",
      "bestRun",
      "updatedAt",
      "folder",
      "meta:domain",
    ])
      expect(proto).toContain(id);
    setLaunchOverrideForTest(null);
  });

  it("has the star and drag handle in the Name cell and a plain Experiments count", async () => {
    const { setLaunchOverrideForTest } = await import(
      "src/launch/launchSwitch"
    );
    setLaunchOverrideForTest({
      showUnreleased: false,
      launch: true,
      madeReal: [],
    });
    const { datasetListColumns } = await import(
      "src/sections/develop/datasetListColumns"
    );
    const cols = datasetListColumns({
      query: "",
      rowActions: {},
      canEdit: true,
      canDelete: true,
      draggable: true,
      real: true,
    });
    // The columns the list ships, and the ⋯ column (the table renders
    // every def it gets, whatever the layout's catalog holds).
    expect(cols.map((c) => c.id)).toEqual([
      "name",
      "numberOfDatapoints",
      "numberOfExperiments",
      "updatedAt",
      "createdAt",
      "owner",
      "numberOfOptimisations",
      "derivedDatasets",
      "source",
      "actions",
    ]);
    const proto = datasetListColumns({
      query: "",
      rowActions: {},
      canEdit: true,
      canDelete: true,
      real: false,
    }).map((c) => c.id);
    for (const id of ["lastExperiment", "baseline", "bestRun", "updatedAt"])
      expect(proto).toContain(id);
    const rows = cols.find((c) => c.id === "numberOfDatapoints");
    expect(rows.description).toBe("Rows in this dataset");
    const name = cols.find((c) => c.id === "name");
    const el = name.cell({ row: { original: { id: "d", name: "n" } } });
    expect(el.props.star).toBe(true);
    expect(el.props.draggable).toBe(true);
    const exp = cols.find((c) => c.id === "numberOfExperiments");
    const cell = exp.cell({ row: { original: {} }, getValue: () => 2 });
    expect(cell.props.value).toBe(2);
    setLaunchOverrideForTest({
      showUnreleased: false,
      launch: true,
      madeReal: ["list.organize.folders"],
    });
    const folderCell = datasetListColumns({
      real: true,
      rowActions: {},
      draggable: true,
    })
      .find((column) => column.id === "name")
      .cell({ row: { original: { id: "d", name: "n" } } });
    expect(folderCell.props.draggable).toBe(true);
    expect(folderCell.props.star).toBe(true);
    setLaunchOverrideForTest(null);
  });

  it("offers stars, metadata, folders and agents in a production build", async () => {
    const { datasetCaps } = await asProductionBuild(
      "src/sections/develop/realBackendCaps",
    );
    expect(datasetCaps()).toMatchObject({
      real: true,
      listStars: true,
      listMetadata: true,
      listOrganize: true,
      listFolders: true,
      listFilters: true,
      searchScope: "full",
    });
    const { offeredOrganizeItems } = await import(
      "src/sections/develop/organize/organizeItems"
    );
    expect(offeredOrganizeItems().map((item) => item.kind)).toEqual([
      "metadata",
      "folder",
      "agents",
    ]);
  });
});

describe("L1 the row menu shows only the actions the host passes", () => {
  it("drops items without an action and tidies dividers", async () => {
    const { tidyMenu } = await import("src/sections/develop/datasetList");
    const f = () => {};
    const items = [
      { label: "Open", run: f },
      { label: "Open experiments", run: undefined },
      { divider: true, key: "d1" },
      { label: "Edit details…", run: undefined },
      { label: "Duplicate", run: f },
      { label: "Download…", run: undefined },
      { divider: true, key: "d2" },
      { divider: true, key: "d3" },
      { label: "Delete…", run: f },
      { divider: true, key: "d4" },
    ];
    expect(tidyMenu(items).map((i) => i.label ?? i.key)).toEqual([
      "Open",
      "d1",
      "Duplicate",
      "d2",
      "Delete…",
    ]);
  });

  it("names exactly the real row actions", async () => {
    const { REAL_ROW_ACTIONS } = await import(
      "src/sections/develop/realBackendCaps"
    );
    expect([...REAL_ROW_ACTIONS].sort()).toEqual(
      ["copyId", "copyLink", "download", "duplicate", "open", "remove"].sort(),
    );
  });
});
