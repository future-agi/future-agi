import { useSyncExternalStore } from "react";
import { keyGate } from "src/sections/common/agents/keyGate";
import { unmetChoices } from "src/sections/common/agents/preflightCopy";
import { GITHUB_SOURCE, UPLOAD_SOURCE } from "./connectSources";
import {
  ZIP_KIND,
  kindOf,
  uploadDetailsOf,
  uploadIconOf,
} from "src/sections/common/agents/uploadKind";

const DRAFT_KEYS = {
  [GITHUB_SOURCE]: "agents.connect.github.draft",
  [UPLOAD_SOURCE]: "agents.connect.upload.draft",
};

// Only GitHub and the upload keep a draft. Any other source (Vapi, Retell,
// LiveKit, phone) has none, so it never reads or clears GitHub's.
const keyOf = (source = GITHUB_SOURCE) => DRAFT_KEYS[source] || null;

// sessionStorage fires no event in its own tab, so saves and clears announce themselves.
const DRAFTS_CHANGED = "connect-drafts-changed";
let draftsVersion = 0;
export function announceDraftsChanged() {
  draftsVersion += 1;
  window.dispatchEvent(new Event(DRAFTS_CHANGED));
}
const onDraftsChanged = (notify) => {
  window.addEventListener(DRAFTS_CHANGED, notify);
  return () => window.removeEventListener(DRAFTS_CHANGED, notify);
};
/** Re-renders the caller whenever a connect or build draft is saved or cleared. */
export const useDraftsVersion = () =>
  useSyncExternalStore(onDraftsChanged, () => draftsVersion);

export function readConnectDraft(source, key) {
  const storageKey = key || keyOf(source);
  if (!storageKey) return null;
  try {
    const raw = sessionStorage.getItem(storageKey);
    const draft = raw ? JSON.parse(raw) : null;
    return draft && typeof draft === "object" ? draft : null;
  } catch {
    return null;
  }
}

export function saveConnectDraft(draft, source, key) {
  const storageKey = key || keyOf(source);
  if (!storageKey) return false;
  try {
    sessionStorage.setItem(storageKey, JSON.stringify(draft));
    announceDraftsChanged();
    return true;
  } catch {
    return false;
  }
}

export function clearConnectDraft(source, key) {
  const storageKey = key || keyOf(source);
  if (!storageKey) return false;
  try {
    sessionStorage.removeItem(storageKey);
    announceDraftsChanged();
    return true;
  } catch {
    return false;
  }
}

export const hasConnectDraft = (source) => readConnectDraft(source) !== null;

export const selectionKey = (...parts) => JSON.stringify(parts);

export const credentialsOf = (held, key) =>
  held?.key === key
    ? { secretFiles: [], ...held }
    : { key, values: {}, extra: [], secretFiles: [] };

export const credentialFileRefs = (secretFiles = []) =>
  (secretFiles || []).map((file) => file?.secret_ref).filter(Boolean);

export const shownEnvValues = (credentials, envNames) => {
  const shown = new Set([...envNames, ...credentials.extra]);
  return Object.fromEntries(
    Object.entries(credentials.values).filter(
      ([envName, value]) => value && shown.has(envName),
    ),
  );
};

export const preflightRequiredNames = (result) =>
  (result?.credentials?.requirements || [])
    .filter(
      (item) => item?.required && item.kind !== "file" && item.environment_name,
    )
    .map((item) => item.environment_name);

export const preflightMissingNames = (result) =>
  (result?.credentials?.requirements || [])
    .filter(
      (item) =>
        item?.required &&
        item.status === "missing" &&
        item.kind !== "file" &&
        item.environment_name,
    )
    .map((item) => item.environment_name);

export const preflightMissingFileNames = (result) =>
  (result?.credentials?.requirements || [])
    .filter(
      (item) =>
        item?.required &&
        item.status === "missing" &&
        item.kind === "file" &&
        item.environment_name,
    )
    .map((item) => item.environment_name);

export const preflightRejectedNames = (result) => keyGate(result).rejected;

const normalizeSourceFiles = (raw) => {
  const list = Array.isArray(raw) ? raw : typeof raw === "string" ? [raw] : [];
  return [
    ...new Set(list.map((path) => String(path ?? "").trim()).filter(Boolean)),
  ];
};

export const preflightEnvSources = (result) => {
  const out = {};
  (result?.credentials?.requirements || []).forEach((item) => {
    const name = String(item?.environment_name ?? "").trim();
    if (!name) return;
    const files = normalizeSourceFiles(item?.source_files ?? item?.source_file);
    if (!files.length) return;
    out[name] = [...new Set([...(out[name] || []), ...files])];
  });
  return out;
};

export const mergeEnvSources = (...maps) => {
  const out = {};
  maps.forEach((map) => {
    if (!map || typeof map !== "object") return;
    Object.entries(map).forEach(([name, raw]) => {
      const files = normalizeSourceFiles(raw);
      if (!files.length) return;
      out[name] = [...new Set([...(out[name] || []), ...files])];
    });
  });
  return out;
};

export const preflightChoiceGroups = (result) =>
  unmetChoices(result).map((choice) => ({
    names: [...new Set(choice.options.flat().map(String))],
    label: choice.options.map((option) => option.join(" + ")).join(" or "),
  }));

export const draftHasProgress = (draft) =>
  draft.stage === "details" ||
  !!draft.scanId ||
  !!draft.folder ||
  !!draft.link?.trim() ||
  !!draft.repository ||
  !!draft.name?.trim();

/** A strip row for a kept upload or GitHub connect draft, keyed by its source. */
export function connectDraftRow(source, draft) {
  if (!draft || !draftHasProgress(draft)) return null;
  if (source === UPLOAD_SOURCE) {
    const { folder } = draft;
    return {
      key: source,
      icon: uploadIconOf(folder),
      name: folder?.name || draft.name?.trim() || "Upload",
      details: folder ? uploadDetailsOf(folder) : "",
      scanId: draft.scanId || null,
      doneLabel: "Uploaded and read",
      idleLabel: folder ? "Uploaded" : "",
      discardLabel:
        kindOf(folder) === ZIP_KIND
          ? "Discard this ZIP"
          : "Discard this folder",
    };
  }
  if (source !== GITHUB_SOURCE) return null;
  return {
    key: source,
    icon: "solar:code-square-linear",
    name:
      draft.repository?.full_name ||
      draft.link?.trim() ||
      draft.name?.trim() ||
      "GitHub",
    // The flow only resumes a scan it knows the source of.
    scanId: draft.scanSource ? draft.scanId || null : null,
    doneLabel: "Repository read",
    discardLabel: "Discard this repository",
  };
}
