// World & tools → Sources: the files an environment is built from, what each
// is used as and who reads it in a run. Ids match the sources API.

import { ROLES, isSaved } from "src/api/simulate-environments/sourceRoles";
import { relativeTime } from "src/utils/format-time";

export {
  ROLES,
  VISIBILITY,
  isSaved,
} from "src/api/simulate-environments/sourceRoles";

export const missingSnapshotMessage = (generation) =>
  generation?.error === "source_world_snapshot_missing"
    ? "This environment was built before uploaded sources were supported, so it has no world snapshot. Build a new environment and add the source there."
    : null;

// The backend's reason this environment can't take sources, or null. A failed
// build has no world snapshot either, but the backend's reason reads as "too
// old", so it gets its own.
export const uploadOff = (capabilities, buildFailed = false) => {
  if (capabilities?.upload?.enabled !== false) return null;
  return buildFailed
    ? "The build didn't finish, so there's no world to add sources to yet. Fix the build and run it again."
    : capabilities.upload.reason;
};

// What a PDF ticked "Use as policy" is labelled everywhere it's listed.
export const POLICY_LABEL = "Policy · graded during design";

const MB = 1024 * 1024;
export const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

// What the world's records are, by the sources summary's `ui.data_mode`.
const DATA_MODES = {
  real_records: "Real records, a private sample",
  synthetic: "Synthetic data",
};

export const purposeLabel = (value) =>
  ROLES.find((role) => role.id === value)?.label || value || "—";

// Connectors that aren't built yet: one quiet line in the Add source menu.
export const UNAVAILABLE_CONNECTORS = [
  { id: "drive", name: "Google Drive", icon: "logos:google-drive" },
  { id: "notion", name: "Notion", icon: "logos:notion-icon" },
  { id: "confluence", name: "Confluence", icon: "logos:confluence" },
  { id: "salesforce", name: "Salesforce", icon: "logos:salesforce" },
];

// The same import from code, as the Add source menu copies it.
export const dataImportCommand = (envId, source) =>
  `fi api data import ./${source?.name || "orders.csv"} --environment ${envId || "<env>"} --role ${source?.role || "seed_records"} --visibility ${source?.visibility || "tool"} --preview`;

// What the file feeds once saved: rules from what reading it found, the
// accepted scenarios that cite it, and its table. `count` is the Used by cell.
export const usageOf = (source) => {
  const parsed = source.ui?.parsed;
  const saved = isSaved(source);
  const rules =
    saved && source.role === "policy" && parsed?.kind === "text"
      ? parsed.passages.filter((passage) => passage.rule)
      : [];
  const scenarios = saved ? source.ui?.scenarios || [] : [];
  const seeds =
    saved && source.role === "seed_records" && parsed?.kind === "table"
      ? [parsed]
      : [];
  return {
    rules,
    scenarios,
    seeds,
    count: rules.length + scenarios.length + seeds.length,
  };
};

// Rows the reader turned away, before or after the file is saved.
export const rejectedRowsOf = (source) =>
  source.ui?.parsed?.rejected?.length ||
  Number(/^(\d+) of/.exec(source.status_note || "")?.[1]) ||
  0;

// Each participant's view of the saved files: who reads which, and how.
export const participantFilesOf = (sources) => {
  const files = { agent: [], caller: [], evaluator: [] };
  sources.forEach((source) => {
    if (source.visibility === "agent")
      files.agent.push({ source, how: "in its context" });
    if (source.visibility === "tool")
      files.agent.push({ source, how: "only through the world's tools" });
    files.evaluator.push({
      source,
      how:
        source.visibility === "evaluator"
          ? "only the grader"
          : "to grade against",
    });
  });
  return files;
};

// Why a pick can't be uploaded under the route's limits, or null.
export const overUploadLimit = (files, limits) => {
  if (!limits) return null;
  const total = files.reduce((sum, file) => sum + file.size, 0);
  const fits =
    files.length <= limits.max_files &&
    total <= limits.max_total_bytes &&
    files.every((file) => file.size <= limits.max_file_bytes);
  return fits
    ? null
    : `Upload up to ${limits.max_files} files, ${Math.round(limits.max_file_bytes / MB)} MB a file and ${Math.round(limits.max_total_bytes / MB)} MB in all.`;
};

export const SOURCES_COPY = {
  title: (n) => `Sources · ${n}`,
  subtitle: {
    empty:
      "The files and data this world is built from. None yet: attach one in builder chat, or add it here.",
    notSaved: (n) =>
      `${n} not saved yet. Accept the builder's proposal to add ${n === 1 ? "it" : "them"} to the world.`,
    saved: (summary, notSaved) =>
      [
        DATA_MODES[summary?.ui?.data_mode],
        summary?.snapshot_digest &&
          `snapshot ${summary.snapshot_digest.replace(/^sha256:/, "").slice(0, 12)}`,
        summary?.ui?.saved_at && `updated ${relativeTime(summary.ui.saved_at)}`,
        notSaved && `${notSaved} not saved yet`,
      ]
        .filter(Boolean)
        .join(" · "),
  },
  add: "Add source",
  columns: [
    "Source",
    "Type",
    "Used as",
    "Who reads it",
    "State",
    "Version",
    "Used by",
    "",
  ],
  state: {
    reading: "Reading…",
    ready: "Ready",
    not_saved: "Not saved yet",
    unreadable: "Can't read",
    unsupported: "Not supported",
  },
  // A problem says what in the cell and how to fix it on hover.
  problem: {
    rows_rejected: (source) => {
      const n = rejectedRowsOf(source);
      return {
        short: n ? `${plural(n, "row")} rejected` : "Rows rejected",
        hint: "Open it to see which rows and why.",
      };
    },
    unreadable: (source) => ({
      short: "Can't read",
      hint:
        source.status_note || "No text to read. Upload a text version instead.",
    }),
    // Names what this route takes, not everything the reader understands.
    unsupported: (source, formats = []) => ({
      short: "Not supported",
      hint: `Can't read .${source.ext} files. Upload takes ${formats.map((ext) => ext.toUpperCase()).join(", ")}. Export it as a PDF and upload that.`,
    }),
  },
  yourCopy: "your copy",
  version: (n) => `v${n}`,
  usedBy: (n) => (n ? `${n} item${n === 1 ? "" : "s"}` : "Nothing yet"),
  remove: (name) => `Remove ${name}`,
  removeHint: (saved) =>
    saved
      ? "Remove from this environment. New versions stop using it; past runs keep it."
      : "Remove. It isn't in the world yet.",
  removeTitle: (source) =>
    isSaved(source)
      ? `Remove ${source.name} from this environment?`
      : `Remove ${source.name}?`,
  removeBody: (source) => {
    if (!isSaved(source))
      return "It isn't in the world yet. Its reading and mapping are discarded; add it again from Sources.";
    const { rules, scenarios, seeds } = usageOf(source);
    const users = [
      rules.length && plural(rules.length, "rule"),
      scenarios.length && plural(scenarios.length, "scenario"),
      seeds.length && plural(seeds.length, "seed table"),
    ].filter(Boolean);
    return `New versions won't use it. ${users.length ? `It's used by ${users.join(", ")}. They keep citing it on the versions they were made on. ` : ""}Past runs still show it. You can restore it from Removed.`;
  },
  removeConfirm: "Remove",
  personal: "Personal data · choose how to handle it",
  choose: "Choose",
  // A Knowledge base file that changed since the environment's copy of it.
  refresh: {
    changed: "Changed",
    changedHint: "Changed in the Knowledge base since you added it",
    open: "Review changes",
    openFor: (filename) => `Review changes to ${filename}`,
    draftFirst: "Save or discard the current draft first.",
    title: (filename) => `Changes to ${filename || "this file"}`,
    subtitle:
      "Your copy vs the current file. Ticked items update the environment.",
    changes: (n) => `${plural(n, "change")} in the file`,
    stale: (n) => `${plural(n, "scenario")} out of date`,
    changeTitle: (change) =>
      [
        change.location?.page != null && `Page ${change.location.page}`,
        { changed: "Changed", added: "Added", removed: "Removed" }[change.kind],
      ]
        .filter(Boolean)
        .join(" · "),
    affects: (scenarios) =>
      scenarios.length
        ? `Also updates ${scenarios.map((one) => one.name).join(", ")}`
        : "",
    staleReason: (location) =>
      location?.page != null
        ? `Cites page ${location.page}, which is gone or has moved in the file. Ticked, it leaves the scenarios.`
        : "Cites a part that is no longer in the file. Ticked, it leaves the scenarios.",
    include: (name) => `Update ${name}`,
    includeAll: (group) => `Update all: ${group}`,
    removedSign: "Removed",
    addedSign: "Added",
    keptText: "Not updated. Keeps your current text.",
    keptScenario: "Not updated. The scenario stays as it is.",
    wholeFile: "This file updates as a whole: every change goes in together.",
    creates: (versions, withSuite) =>
      withSuite
        ? `Saves environment v${versions.environment} and scenarios v${versions.suite}`
        : `Saves environment v${versions.environment}`,
    toDraft:
      "Adds the changes to the draft. Validate and save it from the Save bar.",
    cancel: "Cancel",
    apply: (n) => (n ? `Apply ${plural(n, "change")}` : "Apply changes"),
    applying: "Applying…",
    saved: (refresh) =>
      [
        refresh.environment_version &&
          `environment v${refresh.environment_version.version_number}`,
        refresh.suite_version &&
          `scenarios v${refresh.suite_version.version_number}`,
      ]
        .filter(Boolean)
        .join(" and "),
    savedAs: (names) => `Saved as ${names}.`,
    leftOpen:
      "Applied to the draft. Save it from the Save bar to make the new versions.",
    failed: (code) =>
      `Couldn't apply the changes${code ? ` (${code})` : ""}. Try again.`,
    empty: "No changes to review",
    emptyBody: "Your copy matches the current file.",
    loadError: "Couldn't load the changes",
  },
  inRun: (files) =>
    `In a run · agent ${files.agent.length} · caller ${files.caller.length} · grader ${plural(files.evaluator.length, "file")}`,
  inRunDetail: (files) =>
    [
      ...[
        ["agent", "Agent"],
        ["caller", "Caller"],
        ["evaluator", "Grader"],
      ].map(
        ([key, label]) =>
          `${label}: ${files[key].length ? files[key].map(({ source, how }) => `${source.name} (${how})`).join(", ") : "none"}`,
      ),
      "From each file's Who reads it, set by how it's used and changeable on the file.",
    ].join("\n"),
  removed: (n) => `Removed · ${n}`,
  removedNote: "New versions don't use it. Past runs still show it.",
  restore: "Restore",
  restored: (name) => `Restored ${name}.`,
  readFailed: "Couldn't read these files. Try again in a moment.",
  usePolicy: "Use as policy",
  pdfPolicyOnly:
    "Only a PDF can be used as a policy. Other files are read as reference.",
  policyHint:
    "Policy mode proposes supported instructions as rules. Other passages stay as reference.",
  readFiles: "Read files",
  menu: {
    upload: "Upload files",
    uploadLimit: (limits) =>
      limits ? `up to ${Math.round(limits.max_file_bytes / MB)} MB` : "",
    uploadHint: (limits) =>
      limits
        ? `${limits.formats.map((ext) => ext.toUpperCase()).join(", ")} · up to ${Math.round(limits.max_file_bytes / MB)} MB a file · ${limits.max_files} files or ${Math.round(limits.max_total_bytes / MB)} MB at a time`
        : "",
    kb: "From the Knowledge base",
    kbHint: "Copies the file into this environment. It isn't linked live.",
    code: "From code",
    codeNote: "copy the command",
    copied: "Command copied. Run it in your terminal.",
    copyFailed: "Couldn't copy the command.",
    unavailable: "Not available yet",
  },
};

// A Knowledge base file whose content the server can't find: trying again
// fails the same way, so the way out is another file.
// The source reviews API names it in `error`, as hosted harness refusals do.
export const isKbFileMissing = (error) =>
  [error?.error, error?.code].includes("source_content_unavailable");

// `knowledge` is the picked items ({ selection: { kb_id }, name }); the error's
// `details` names the file the server couldn't read, when it knows it.
export const KB_FILE_MISSING_COPY = {
  message: (knowledge = [], error) => {
    const {
      kb_id: kbId,
      file_name: fileName,
      unreadable_files: unreadableFiles,
    } = error?.details ?? {};
    const kbName = knowledge.find(
      (item) => item.selection?.kb_id === kbId,
    )?.name;
    const names = knowledge.map((item) => item.name).filter(Boolean);
    const isUploadedSource =
      !kbId &&
      (Boolean(error?.details?.source_id) ||
        (Array.isArray(unreadableFiles) && unreadableFiles.length > 0) ||
        names.length === 0);
    if (isUploadedSource) {
      const fileNames = Array.isArray(unreadableFiles)
        ? unreadableFiles.map((item) => item?.file_name).filter(Boolean)
        : [];
      if (fileNames.length === 1) {
        return `We couldn't read ${fileNames[0]}. Remove it or upload it again.`;
      }
      if (fileNames.length > 1) {
        return `We couldn't read ${fileNames.join(", ")}. Remove them or upload them again.`;
      }
      if (fileName) {
        return `We couldn't read ${fileName}. Remove it or upload it again.`;
      }
    }
    const from = kbName || names.join(", ") || "the Knowledge base";
    const what = fileName ? `${fileName} from ${from}` : `a file from ${from}`;
    return `Couldn't read ${what}. Upload it again in the Knowledge base, or pick another file.`;
  },
  chooseAnother: "Choose another",
  dismiss: "Dismiss",
};

// One switch for every source in a review, shown next to them (not folded away)
// because it changes what the agent under test can see.
export const SOURCE_VISIBILITY_COPY = {
  title: "Visible to the tested agent",
  value: (visible) =>
    visible
      ? "On for all sources. The agent under test can look up approved facts in them."
      : "Off for all sources. Only the simulator uses them; the agent under test can't see them.",
};
