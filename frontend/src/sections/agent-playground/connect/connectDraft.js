import { GITHUB_SOURCE, UPLOAD_SOURCE } from "./connectSources";

const DRAFT_KEYS = {
  [GITHUB_SOURCE]: "agents.connect.github.draft",
  [UPLOAD_SOURCE]: "agents.connect.upload.draft",
};

// Only GitHub and the upload keep a draft. Any other source (Vapi, Retell,
// LiveKit, phone) has none, so it never reads or clears GitHub's.
const keyOf = (source = GITHUB_SOURCE) => DRAFT_KEYS[source] || null;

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

export const preflightRejectedNames = (result) => {
  const names = new Set((result?.rejected || []).map(String).filter(Boolean));
  (result?.credentials?.probe || []).forEach((probe) => {
    if (probe?.rejected || (probe && !probe.ok && !probe.retryable)) {
      (probe.aliases || []).forEach((alias) => {
        if (alias) names.add(String(alias));
      });
    }
  });
  return [...names];
};

export const draftHasProgress = (draft) =>
  draft.stage === "details" ||
  !!draft.scanId ||
  !!draft.folder ||
  !!draft.link?.trim() ||
  !!draft.repository ||
  !!draft.name?.trim();
