import {
  SUBFOLDER_MAX_LENGTH,
  SUBFOLDER_PATTERN,
  normalizeSubfolder,
} from "src/api/simulate-environments/preflightPayload";

export const ENTRY_REASON_LABELS = {
  start_command: "Dockerfile start command",
  serves: "serves requests",
  picked: "picked by the scan",
  runnable: "code file",
};

export const UPLOAD_ENTRY_HELP =
  "The file that starts the agent, relative to the top of the folder. Pick another file we found if this one is wrong.";
export const REPO_ENTRY_HELP =
  "The file that starts the agent, relative to the repository root. Pick another file we found if this one is wrong.";

export const ENTRY_PATH_ERROR =
  "Enter a relative file path, like src/server.ts. Leave out a leading / and any .. folder.";

export const isValidEntryPath = (value) => {
  const path = String(value ?? "");
  return (
    path.length > 0 &&
    path.length <= SUBFOLDER_MAX_LENGTH &&
    SUBFOLDER_PATTERN.test(path)
  );
};

export function entryOptionsOf(agent) {
  const options = (agent?.entryOptions || []).filter(
    (option) =>
      isValidEntryPath(option?.path) &&
      Object.hasOwn(ENTRY_REASON_LABELS, option.reason),
  );
  const entry = agent?.entry || "";
  if (!entry || options.some((option) => option.path === entry)) return options;
  return [{ path: entry, reason: "picked" }, ...options];
}

export function entryError(value, { folder = "", options = [] } = {}) {
  const path = String(value ?? "").trim();
  if (!path) return null;
  if (!isValidEntryPath(path)) return ENTRY_PATH_ERROR;
  if (options.some((option) => option.path === path)) return null;
  const root = normalizeSubfolder(folder);
  if (root && !path.startsWith(`${root}/`)) {
    return `Pick a file inside ${root}/, the agent's folder.`;
  }
  return null;
}

export const pickedEntry = (typed, fallback) =>
  String(typed ?? "").trim() || fallback || "";
