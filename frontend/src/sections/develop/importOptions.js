// One list of ways to fill a dataset (DL#3, DL#4): the Add dataset drawer
// shows all of them; the Add rows drawer drops the dataset-only ones and
// adds `From traces`. Same order, icons and copy in both.
// options-truth L5 G5 (the interface contract): a door is listed only when it previews what it
// creates and ends on a dataset. the interface contract: Hugging Face (repo@revision, the
// licence in the v1 note) and the interface contract-8a Generate synthetic rows are listed.
// Restore row 7 (production 24cc6576 lists it first in both drawers): `Add
// data using SDK` opens a dialog with Python, TypeScript and cURL code for
// the dataset (served by develops/add_rows_sdk/).
import { isPrototypeMode } from "src/utils/prototype";
import { isLaunchBuild, isSurfaceShown } from "src/launch/launchSwitch";
import {
  PROPOSED_ADD_ROWS_COPY,
  PROPOSED_HF_IMPORT_COPY,
} from "./importAvailabilityCopy";

const DOCS = "https://docs.futureagi.com/docs/dataset";

export const IMPORT_OPTIONS = Object.freeze([
  {
    id: "addSdk",
    title: "Add data using SDK",
    subTitle: "Add SDK to import your data to our system",
    iconify: "solar:code-square-linear",
  },
  {
    id: "uploadFile",
    title: "Upload a file",
    subTitle: "CSV, JSON or JSONL, up to 25 MB",
    iconify: "solar:upload-linear",
    docs: `${DOCS}/features/upload-file`,
    docsLabel: "CSV format",
  },
  {
    id: "fromProduction",
    title: "From production traces",
    subTitle: "Import selected Observe traces, spans or session traces as rows",
    iconify: "solar:plug-circle-linear",
    docs: `${DOCS}/features/from-traces`,
  },
  {
    id: "manuallyCreateDataset",
    title: "Start with a blank grid",
    subTitle: "Name it, pick the columns, type rows yourself",
    iconify: "solar:widget-add-linear",
    datasetOnly: true,
  },
  {
    id: "addFromExistingDataset",
    title: "Copy from another dataset",
    subTitle: "Copy rows from another dataset, field by field",
    iconify: "solar:copy-linear",
  },
  {
    id: "taskSuite",
    title: "Task suite",
    subTitle: "Agent tasks with a start state and end-state checks",
    iconify: "solar:clipboard-check-linear",
    datasetOnly: true,
  },
  {
    id: "importFromHuggingface",
    title: "Hugging Face",
    // L5 (hf:drawer): revisions and curated-first exist only in prototype.
    subTitle: isPrototypeMode()
      ? "A public dataset at a revision; benchmarks first"
      : "A public dataset from the Hugging Face Hub",
    icons: "hugging_face",
  },
  // the interface contract-8a: describe the dataset and its columns; the generator writes it.
  {
    id: "createSyntheticData",
    title: "Generate synthetic rows",
    subTitle: "Describe the rows and their columns; a model writes them",
    iconify: "solar:magic-stick-3-linear",
    datasetOnly: true,
  },
]);

/** The Add rows drawer's list: no dataset-only paths, plus a blank row. */
export const ROW_IMPORT_OPTIONS = Object.freeze([
  {
    id: "empty-row",
    title: "Add a blank row",
    subTitle: "Opens in the Row view; type the values there",
    iconify: "solar:add-square-linear",
  },
  ...IMPORT_OPTIONS.filter((o) => !o.datasetOnly),
]);

export const DATASETS_DOCS = DOCS;

// DSX launch integration (the capability contract; inventory create:drawer,
// create:blank-grid, create:task-suite, create:from-production): a launch
// build's New dataset drawer offers only the doors dev serves. From
// production traces opens the Add-data sheet, which writes Observe rows
// through tracer/dataset/ (dataset.fromProduction). Task suite is offered: the
// create route stores its kind and environment.
const LAUNCH_HIDDEN_CREATE = Object.freeze({
  fromProduction: () => !isSurfaceShown("dataset.fromProduction"),
  manuallyCreateDataset: () => !isSurfaceShown("dataset.imports.blankGrid"),
});

/** Whether the New dataset drawer offers door `id` in this build. */
export const createDoorShown = (id) => !(LAUNCH_HIDDEN_CREATE[id]?.() ?? false);

/** The server's installed dependency enables import in every build. */
export const huggingFaceImportDisabled = (capability) =>
  capability?.allowed !== true ||
  capability?.isKnown === false ||
  capability?.isLoading === true ||
  capability?.isError === true;

export const huggingFaceImportNeedsRetry = (capability) =>
  !capability?.isLoading &&
  (capability?.isError === true ||
    capability?.isKnown === false ||
    typeof capability?.allowed !== "boolean");

const huggingFaceImportNotice = (capability) => {
  if (capability?.isLoading)
    return "Checking Hugging Face import availability.";
  if (huggingFaceImportNeedsRetry(capability))
    return "Could not check Hugging Face import availability.";
  return capability?.reason || PROPOSED_HF_IMPORT_COPY.notice;
};

/** The New dataset drawer's doors in this build (render time). */
export const offeredImportOptions = (huggingFaceCapability) =>
  IMPORT_OPTIONS.filter((o) => createDoorShown(o.id)).map((option) =>
    huggingFaceImportDisabled(huggingFaceCapability) &&
    option.id === "importFromHuggingface"
      ? {
          ...option,
          disabled: true,
          disabledReason: huggingFaceImportNotice(huggingFaceCapability),
        }
      : option,
  );

/** File and blank-row choices keep their existing write behavior. */
export function rowImportOption(option, huggingFaceCapability) {
  if (
    option.id === "importFromHuggingface" &&
    huggingFaceImportDisabled(huggingFaceCapability)
  ) {
    return {
      ...option,
      subTitle:
        huggingFaceCapability?.isLoading ||
        huggingFaceImportNeedsRetry(huggingFaceCapability)
          ? huggingFaceImportNotice(huggingFaceCapability)
          : PROPOSED_HF_IMPORT_COPY.addSubtitle,
      disabled: true,
      disabledReason: huggingFaceImportNotice(huggingFaceCapability),
    };
  }
  if (!isLaunchBuild()) return option;
  // The classic dialog adds a chosen count immediately, not a pending Row view.
  if (option.id === "empty-row") {
    return {
      ...option,
      subTitle: PROPOSED_ADD_ROWS_COPY.emptyRowSubtitle,
    };
  }
  return option;
}

const ROW_OPTION = Object.fromEntries(ROW_IMPORT_OPTIONS.map((o) => [o.id, o]));

/**
 * IT-R1 G5 P3: the dataset page's `Add rows ▾` sheet, most-used first and
 * the blank row last. (`From sessions` is the Sessions tab of the same
 * production sheet, so it is not a second card.)
 */
export const ADD_ROWS_OPTIONS = Object.freeze([
  // Restore row 7: production lists the SDK door first here too.
  ROW_OPTION.addSdk,
  {
    ...ROW_OPTION.fromProduction,
    subTitle:
      "Observe rows from the last 7 days; starts with failing evaluations",
  },
  ROW_OPTION.uploadFile,
  {
    id: "paste",
    title: "Paste",
    subTitle: "CSV, TSV or JSON lines from a spreadsheet or a log",
    iconify: "solar:clipboard-linear",
  },
  ROW_OPTION.addFromExistingDataset,
  {
    ...ROW_OPTION.importFromHuggingface,
    // L5 (hf:drawer): the real add writes the rows straight into the dataset.
    subTitle: isPrototypeMode()
      ? "Rows of a public dataset at a revision, as pending changes"
      : "Rows of a public dataset, added to this dataset now",
  },
  // the interface contract-8a: a model drafts rows like the dataset's; they are reviewed first.
  {
    id: "generateRows",
    title: "Generate rows",
    subTitle:
      "A model drafts rows like yours; you review them before they're added",
    iconify: "solar:magic-stick-3-linear",
  },
  ROW_OPTION["empty-row"],
]);
