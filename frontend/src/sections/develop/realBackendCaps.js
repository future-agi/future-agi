// L1 (the capability contract): what the Datasets list and the dataset grid may
// offer against the REAL backend. A non-prototype build talks to dev's
// Django, which serves the list through `GET datasets/query/` and writes cells
// and rows straight away (`update_cell_value`, `delete_row`). New
// capabilities, including versions, are enabled only through their launch
// gates; unclaimed version writes stay on the classic path.
//
// Prototype mode (the mock world, VITE_PROTOTYPE_MODE) keeps the full DSX
// surface. Unit tests (MODE "test") keep it too, so the existing suites,
// written for the DSX surface, run unchanged; an L1 test switches the real
// set on with setRealBackendForTests(true).
//
// The real set is L6's launch build (launchSwitch.isLaunchBuild: not the
// prototype, not a unit test), so the two switches never disagree.
import {
  isLaunchBuild,
  launchState,
  surfaceShownIn,
} from "src/launch/launchSwitch";
import { productionImportCaps } from "src/sections/common/AddData/productionImportCaps";
import { endpoints } from "src/utils/axios";

let override = null;

/** True when the page talks to the real backend (not the mock world). */
export function isRealBackend() {
  return override ?? isLaunchBuild();
}

/** Tests only: force the real (true) or the prototype (false) set; null resets. */
export function setRealBackendForTests(value) {
  override = value == null ? null : Boolean(value);
}

/**
 * The list columns every list read answers. Last experiment, Baseline, Best and
 * Version have no source on the server.
 */
export const REAL_LIST_COLUMNS = Object.freeze([
  "name",
  "numberOfDatapoints",
  "numberOfExperiments",
  "createdAt",
  "numberOfOptimisations",
  "derivedDatasets",
]);

/** Metadata columns remain absent from both table and picker until qualified. */
export const realListColumnIds = () =>
  datasetCaps(true).listColumns
    ? [
        "name",
        "numberOfDatapoints",
        "numberOfExperiments",
        "owner",
        "updatedAt",
        "createdAt",
        "source",
        "numberOfOptimisations",
        "derivedDatasets",
      ]
    : REAL_LIST_COLUMNS;

/** Columns shown by default on the real backend (the rest one click away).
 * Every default column is served by GET /model-hub/datasets/query/ and fills
 * desktop viewports cleanly without a blank void between Name and Rows. */
export const REAL_LIST_DEFAULT_VISIBLE = Object.freeze([
  "name",
  "numberOfDatapoints",
  "numberOfExperiments",
  "owner",
  "updatedAt",
  "createdAt",
]);

/**
 * Sort fields get-datasets orders by (GetDatasetsView column_mapping); any
 * other field is ignored there, which would leave the list unordered.
 */
export const REAL_SORT_FIELDS = Object.freeze([
  "name",
  "number_of_datapoints",
  "number_of_experiments",
  "number_of_optimisations",
  "created_at",
]);

/** Stale URL/layout Updated sorts retain the int6 fallback while unclaimed. */
export const realListSortFields = () =>
  datasetCaps(true).listColumns
    ? [...REAL_SORT_FIELDS, "updated_at"]
    : REAL_SORT_FIELDS;

/** The real list keeps its newest-created default; Updated is an optional sort. */
export const REAL_DEFAULT_SORT = "created_at:desc";

/**
 * The row-menu items that work on the real backend: open, duplicate (dev's
 * `clone-dataset`, sent as dev reads it: no dry run, which dev does not
 * know and would answer with a real copy), copy link / id and delete
 * (`delete_dataset`). Hidden: Open experiments and New experiment
 * (Experiments ships separately). Settings and stars are appended only by
 * their own gates; Organize has independent folder, metadata and agent
 * capabilities. Download requires the independent dataset.export capability;
 * its real adapter reads all current rows.
 */
export const REAL_ROW_ACTIONS = Object.freeze([
  "open",
  "duplicate",
  "download",
  "copyLink",
  "copyId",
  "remove",
]);

/**
 * The capability set of this build. Every flag is a plain boolean; the
 * prototype set has them all on.
 */
export function datasetCaps(real = isRealBackend()) {
  const state = launchState();
  const shown = (id) => !real || surfaceShownIn(id, { ...state, launch: true });
  const versioned =
    !real ||
    (state.madeReal.has("dataset.versions") && shown("dataset.versions"));
  const hasW9DatasetQuery =
    !real || Boolean(endpoints?.develop?.w9?.datasetsQuery);
  const listQueryShown = hasW9DatasetQuery && shown("list.organize.query");
  return Object.freeze({
    real,
    // Datasets list: GET /model-hub/datasets/query/ serves server-backed
    // filters, group-by, facets, and folders when list.organize.query is shown.
    listQuery: !real || listQueryShown ? "w9-query" : "get-datasets",
    listColumns: shown("dataset.list.columns"),
    listFilters: listQueryShown,
    listGroupBy: listQueryShown,
    listFolders: hasW9DatasetQuery && shown("list.organize.folders"),
    listStars: hasW9DatasetQuery && shown("list.organize.star"),
    settings: shown("dataset.settings"),
    duplicateMove: shown("dataset.duplicateMove"),
    listSavedViews: listQueryShown,
    // Visibility only: real metadata writes also require the live server's
    // dataset_metadata.allowed === true. No query/column capabilities follow.
    listMetadata: shown("list.organize.metadata"),
    listOrganize: [
      "list.organize.folders",
      "list.organize.metadata",
      "list.organize.agents",
    ].some(shown),
    listRunningPoll: listQueryShown,
    listFromTracesCommand: !real,
    // The list query searches names, descriptions, tags and column names; the
    // get-datasets fallback only names.
    searchScope: !real || listQueryShown ? "full" : "name",
    // Opening a dataset lands on its Data tab; the Experiments tab is
    // L3/L6's switch, so a real build never opens there by itself.
    openOnExperimentsTab: !real,
    // Versioned writes require both the real capability and its visibility.
    gridWrites: versioned ? "versioned" : "classic",
    pendingChanges: versioned,
    saveVersion: versioned,
    // Download reads an older version through the versions table, and a split
    // or the grid's filter through the table read's filters; each follows its
    // own surface, not the real/prototype switch.
    exportVersions: versioned,
    exportSplits: shown("dataset.splits"),
    // Selection bar items, one capability each. Assign split follows the
    // splits surface. New experiment sends the create's row_ids, and Generate
    // more like these sends the rows as examples (a launch build offers it
    // through SyntheticMoreAction, which follows its own surface switch).
    // Status & tags, Archive and Restore are changes a version saves, so they
    // need versioned writes. Download (n) keeps the picked rows of the table
    // read itself (datasetExport.js).
    selectionSplits: shown("dataset.splits"),
    selectionExperiment: true,
    selectionGenerate: !real,
    selectionStatusTags: versioned,
    selectionDownload: true,
    // hook(F33): align the production-import command with its capability.
    ...productionImportCaps(real),
  });
}

/** True when the grid writes straight to the backend (no change-set). */
export const gridWritesClassic = () => datasetCaps().gridWrites === "classic";
