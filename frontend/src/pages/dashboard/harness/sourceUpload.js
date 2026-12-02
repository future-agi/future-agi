import { uploadHarnessSource } from "src/api/harness/harness";
import { CODE_UPLOAD_COPY } from "src/sections/simulate/environments/codeUpload.constants";

const ignoredDirectories = new Set([
  ".git",
  ".mypy_cache",
  ".next",
  ".pytest_cache",
  ".ruff_cache",
  ".venv",
  "__pycache__",
  "build",
  "dist",
  "node_modules",
  "venv",
]);

const safeEnvironmentTemplates = new Set([
  ".env.example",
  ".env.sample",
  ".env.template",
]);

// The runner parses the multipart under Django's DATA_UPLOAD_MAX_NUMBER_FILES
// and DATA_UPLOAD_MAX_NUMBER_FIELDS limits, both 1000. Each file sends one file
// part plus one `paths` field, so an over-large folder is rejected server-side
// before anything is stored. Reject it here first, with a clear message, so the
// picker never fires a doomed upload.
const ENTRY_FILE_NAMES = [
  "main.py",
  "app.py",
  "agent.py",
  "server.py",
  "bot.py",
  "index.ts",
  "main.ts",
  "server.ts",
  "index.js",
  "main.js",
  "server.js",
];
const CODE_FILE = /\.(py|ts|js|mjs)$/;
const NOT_ENTRY_DIR = /(^|\/)(tests?|__tests__|examples?|docs?)\//;

// The file that most likely starts the agent, or "" so the reader finds it;
// never a lock file or README just because it sorts first.
export function guessEntryFile(fileNames = []) {
  const code = fileNames
    .map(String)
    .filter((path) => CODE_FILE.test(path) && !NOT_ENTRY_DIR.test(path));
  for (const name of ENTRY_FILE_NAMES) {
    const hit = code.find((path) => path.split("/").at(-1) === name);
    if (hit) return hit;
  }
  return "";
}

// A picked folder's files carry webkitRelativePath ("agent/main.py"); a
// dropped folder's carry react-dropzone's path ("/agent/main.py" or
// "./agent/main.py") instead. Both become "agent/main.py".
export const relativePathOf = (file) =>
  file.webkitRelativePath ||
  (typeof file.path === "string" && file.path.replace(/^\.?\//, "")) ||
  file.name;

export const MAX_UPLOAD_FILES = 1000;
export const MAX_UPLOAD_BYTES = 200 * 1024 * 1024;

export function prepareSourceFolder(selectedFiles) {
  const selected = Array.from(selectedFiles || []);
  const files = selected.filter((file) => {
    const parts = relativePathOf(file).split("/");
    const leaf = parts.at(-1).toLowerCase();
    const environmentFile =
      (leaf === ".env" || leaf.startsWith(".env.")) &&
      !safeEnvironmentTemplates.has(leaf);
    return (
      !environmentFile &&
      leaf !== ".ds_store" &&
      !parts.some((part) => ignoredDirectories.has(part))
    );
  });
  const totalBytes = files.reduce((total, file) => total + file.size, 0);
  if (!files.length)
    throw new Error("The selected folder contains no uploadable source files.");
  if (files.length > MAX_UPLOAD_FILES)
    throw new Error(
      `This folder has ${files.length} files; uploads support at most ${MAX_UPLOAD_FILES}. Trim it to your agent's own source, or upload a smaller subfolder.`,
    );
  if (totalBytes > MAX_UPLOAD_BYTES)
    throw new Error("Source uploads support at most 200 MiB.");
  const originalPaths = files.map(relativePathOf);
  const root = originalPaths[0]?.split("/")[0] || "uploaded-agent";
  const stripRoot = originalPaths.every((path) => path.startsWith(`${root}/`));
  return {
    files,
    paths: originalPaths.map((path) =>
      stripRoot ? path.slice(root.length + 1) : path,
    ),
    name: root,
    excludedCount: selected.length - files.length,
    totalBytes,
  };
}

// Sends a prepared folder as one upload, each file with its `paths` field, and
// reports progress in percent.
export function prepareSourceZip(file) {
  if (!file?.name.toLowerCase().endsWith(".zip") || !file.size)
    throw new Error("Choose a ZIP containing the agent source.");
  if (file.size > MAX_UPLOAD_BYTES)
    throw new Error("Source uploads support at most 200 MiB.");
  return { archive: file, name: file.name, totalBytes: file.size };
}

export function uploadSourceFolder(prepared, onPercent) {
  const formData = new FormData();
  if (prepared.archive) formData.append("archive", prepared.archive);
  else
    prepared.files.forEach((file, i) => {
      formData.append("files", file, file.name);
      formData.append("paths", prepared.paths[i]);
    });
  formData.append("name", prepared.name);
  return uploadHarnessSource(formData, (evt) => {
    if (evt?.total) onPercent(Math.round((evt.loaded / evt.total) * 100));
  });
}

// A 400 here is almost always the runner's per-request field-count limit (each
// file sends two fields), so name that cause instead of `otherwise`'s words.
// The axios interceptor exposes the status as `statusCode` (not response.status).
export const uploadErrorText = (error, otherwise) =>
  (error?.statusCode ?? error?.response?.status) === 400
    ? CODE_UPLOAD_COPY.tooManyFiles
    : otherwise(error);
