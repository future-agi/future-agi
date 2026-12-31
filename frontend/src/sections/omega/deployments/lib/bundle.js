// Project bundles for `omega-deploy/1`, built in the browser.
//
// Two sources, one result:
//   - a project folder the user picked: every file is read, the same files
//     `omega deploy` leaves out are left out (and listed), and the rest become
//     a deterministic tar (./tar.js) that is gzipped here;
//   - a .tar.gz that `omega deploy bundle --out` wrote, or any other: it is
//     inflated and checked, and its own bytes are sent unchanged, unless the
//     tool that packed it added members the control plane refuses (./tar.js):
//     then its files are packed again here, as for a picked folder. One that is
//     fine but holds .env or key files is packed again without those. One that
//     holds the project in a single top folder is packed again without it.
// Either way the result carries what the control plane verifies: the gzip
// bytes, their sha256, the uncompressed tar's sha256 (contentSha256), the
// size and a root omega.studio.json that names at least one entry, or, without
// one, the root omega.workflow.json and/or omega.agent.json that `omega init`
// writes, or else a root langgraph.json that names at least one graph (the
// same order `omega dev` and `omega deploy` read a folder in). The control plane checks the rest of langgraph.json (each
// graph's module in the bundle, no setting Omega does not apply) and its
// refusal is shown as it says it.

import { graphFilesOf, startCommandOf, startsWithPython } from "./pythonAgent";
import { TarError, readTar, writeTar } from "./tar";

export const PROJECT_MANIFEST = "omega.studio.json";
export const LANGGRAPH_PROJECT_FILE = "langgraph.json";
const PACKAGE_FILE = "package.json";
/** Packages that the server brings along: no deploy installs them. */
const BROUGHT_ALONG = /^(?:@omega\/|@future-?agi\/omega-core$)/;
// What `omega init` writes in place of omega.studio.json; each file is one
// entry, with the same id and kind `omega dev` gives it.
export const INIT_PROJECT_FILES = [
  { file: "omega.workflow.json", id: "workflow", kind: "workflow" },
  { file: "omega.agent.json", id: "agent", kind: "agent" },
];
const PROJECT_FILES = [
  PROJECT_MANIFEST,
  ...INIT_PROJECT_FILES.map((item) => item.file),
  LANGGRAPH_PROJECT_FILE,
];
const PROJECT_FILES_WORDS = `${PROJECT_FILES.slice(0, -1).join(", ")} or ${PROJECT_FILES[PROJECT_FILES.length - 1]}`;
// EE's DEFAULT_BUNDLE_MAX_BYTES: the largest bundle a control plane accepts.
export const MAX_BUNDLE_BYTES = 24 * 1024 * 1024;
/** Packs a project by hand, run in the folder that holds the project's folder. */
export const PACK_COMMAND =
  "tar --exclude=node_modules --exclude=.git -czf project.tar.gz -C project .";
const PACK_ADVICE = `Choose the project folder instead, or run this in the folder above it, with your folder's name after -C: ${PACK_COMMAND}`;
const MAX_SOURCE_BYTES = 100 * 1024 * 1024;
const MAX_FILES = 20_000;

export class BundleError extends Error {
  constructor(message, problems = []) {
    super(message);
    this.name = "BundleError";
    this.problems = problems;
  }
}

const EXCLUDED_DIRECTORIES = {
  ".omega": "local state",
  node_modules: "dependencies",
  ".git": "version control",
  ".hg": "version control",
  ".svn": "version control",
};
/** The reason of a file that may hold a password, a token or a private key. */
export const MAY_HOLD_SECRETS = "may hold secrets";
const SECRET_FILES = new Set([
  ".npmrc",
  ".netrc",
  ".pypirc",
  "id_rsa",
  "id_ecdsa",
  "id_ed25519",
]);

/** Why `omega deploy` never bundles a file of this name, or undefined. */
export function fileExclusion(name) {
  if (name === ".DS_Store" || name === "Thumbs.db") return "system file";
  if ((name === ".env" || name.startsWith(".env.")) && name !== ".env.example")
    return MAY_HOLD_SECRETS;
  if (SECRET_FILES.has(name)) return MAY_HOLD_SECRETS;
  if (/\.(pem|key|p12|pfx|jks|keystore)$/i.test(name)) return MAY_HOLD_SECRETS;
  return undefined;
}

/** Why a project-relative path is left out of a bundle, or undefined. */
export function exclusionFor(relativePath) {
  const parts = relativePath.split("/");
  for (const part of parts.slice(0, -1)) {
    if (EXCLUDED_DIRECTORIES[part]) return EXCLUDED_DIRECTORIES[part];
  }
  return fileExclusion(parts[parts.length - 1]);
}

/** Directory-walk order: each folder's names in code-unit order, depth first. */
export function compareBundlePaths(a, b) {
  const left = a.split("/");
  const right = b.split("/");
  for (let i = 0; i < Math.min(left.length, right.length); i += 1) {
    if (left[i] !== right[i]) return left[i] < right[i] ? -1 : 1;
  }
  return left.length - right.length;
}

export async function sha256Hex(bytes) {
  const digest = await globalThis.crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest), (byte) =>
    byte.toString(16).padStart(2, "0"),
  ).join("");
}

async function throughStream(bytes, stream) {
  const piped = new Response(bytes).body.pipeThrough(stream);
  return new Uint8Array(await new Response(piped).arrayBuffer());
}

/** A picked File's bytes (FileReader where Blob#arrayBuffer is missing). */
export function readBytes(file) {
  if (typeof file.arrayBuffer === "function")
    return file.arrayBuffer().then((buffer) => new Uint8Array(buffer));
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(new Uint8Array(reader.result));
    reader.onerror = () => reject(reader.error);
    reader.readAsArrayBuffer(file);
  });
}

export async function gzip(bytes) {
  const out = await throughStream(bytes, new CompressionStream("gzip"));
  out[9] = 0xff; // OS "unknown", as `omega deploy` writes it
  return out;
}

export const gunzip = (bytes) =>
  throughStream(bytes, new DecompressionStream("gzip"));

/** Canonical base64 of bytes (the bundle's `data`). */
export function toBase64(bytes) {
  let binary = "";
  const CHUNK = 0x8000;
  for (let i = 0; i < bytes.length; i += CHUNK) {
    binary += String.fromCharCode(...bytes.subarray(i, i + CHUNK));
  }
  return globalThis.btoa(binary);
}

/** The project name and entry count from omega.studio.json, or a BundleError. */
export function readManifest(bytes) {
  let parsed;
  try {
    parsed = JSON.parse(new TextDecoder().decode(bytes));
  } catch {
    throw new BundleError(`${PROJECT_MANIFEST} is not valid JSON.`);
  }
  const entries = parsed?.entries;
  if (!parsed || typeof parsed !== "object" || !Array.isArray(entries)) {
    throw new BundleError(`${PROJECT_MANIFEST} has no entries list.`);
  }
  // No entry is needed where the project is started by a command of its own or
  // names graphs: the server takes both (EE pipeline/bundle.ts checkManifest).
  const command = startCommandOf(parsed);
  const graphs = graphFilesOf(parsed);
  if (entries.length === 0 && command.length === 0 && graphs.length === 0) {
    throw new BundleError(`${PROJECT_MANIFEST} lists no entries.`);
  }
  return {
    file: PROJECT_MANIFEST,
    name: typeof parsed.name === "string" ? parsed.name : null,
    ...(entries.length === 0
      ? {
          runs: command.length
            ? `Started with: ${command.join(" ")}`
            : `Graphs from: ${graphs.join(", ")}`,
        }
      : {}),
    entries: entries.map((entry) => ({
      id: typeof entry?.id === "string" ? entry.id : null,
      label: typeof entry?.label === "string" ? entry.label : null,
      kind: typeof entry?.kind === "string" ? entry.kind : null,
    })),
  };
}

/**
 * The graphs of a LangGraph.js project's langgraph.json, as entries, or a
 * BundleError. `name` is the project's (its folder's name, as `omega deploy`
 * names it), or null when it has none.
 */
export function readLangGraphConfig(bytes, name = null) {
  let parsed;
  try {
    parsed = JSON.parse(new TextDecoder().decode(bytes));
  } catch {
    throw new BundleError(`${LANGGRAPH_PROJECT_FILE} is not valid JSON.`);
  }
  const graphs = parsed?.graphs;
  if (
    !graphs ||
    typeof graphs !== "object" ||
    Array.isArray(graphs) ||
    Object.keys(graphs).length === 0
  ) {
    throw new BundleError(`${LANGGRAPH_PROJECT_FILE} names no graphs.`);
  }
  return {
    file: LANGGRAPH_PROJECT_FILE,
    name: typeof name === "string" && name !== "" ? name : null,
    entries: Object.entries(graphs).map(([id, spec]) => ({
      id,
      label:
        spec && typeof spec === "object" && typeof spec.description === "string"
          ? spec.description
          : null,
      kind: "langgraph",
    })),
  };
}

/**
 * The entries of an `omega init` project (`present` holds each of its root
 * init files that is there, as { file, bytes }), or a BundleError when one is
 * not JSON. `name` is the project's (its folder's name), or null.
 */
export function readInitProject(present, name = null) {
  for (const { file, bytes } of present) {
    try {
      JSON.parse(new TextDecoder().decode(bytes));
    } catch {
      throw new BundleError(`${file} is not valid JSON.`);
    }
  }
  return {
    file: present[0].file,
    name: typeof name === "string" && name !== "" ? name : null,
    entries: present.map(({ file }) => {
      const item = INIT_PROJECT_FILES.find((init) => init.file === file);
      return { id: item.id, label: null, kind: item.kind };
    }),
  };
}

/**
 * The project's summary from its root files (`read(name)` gives a root file's
 * bytes or undefined), or `undefined` when it has no project file.
 */
function projectSummary(read, name) {
  const manifest = read(PROJECT_MANIFEST);
  if (manifest !== undefined) return readManifest(manifest);
  const init = INIT_PROJECT_FILES.map(({ file }) => ({
    file,
    bytes: read(file),
  })).filter((item) => item.bytes !== undefined);
  if (init.length > 0) return readInitProject(init, name);
  const langgraph = read(LANGGRAPH_PROJECT_FILE);
  if (langgraph !== undefined) return readLangGraphConfig(langgraph, name);
  return undefined;
}

/**
 * The build steps of its own that a project asks for, as `read(name)` gives its
 * root files: system packages, extra image lines and a build command (EE
 * builds/build-network.ts). In the words of the file, for the person who wrote it.
 */
export function buildStepsOf(read) {
  const json = (name) => {
    try {
      return JSON.parse(new TextDecoder().decode(read(name)));
    } catch {
      return undefined;
    }
  };
  const filled = (list) => Array.isArray(list) && list.length > 0;
  const build = json(PROJECT_MANIFEST)?.build;
  return [
    ...["systemPackages", "dockerfileLines", "command"]
      .filter((field) => filled(build?.[field]))
      .map((field) => `build.${field} in ${PROJECT_MANIFEST}`),
    ...(filled(json(LANGGRAPH_PROJECT_FILE)?.dockerfile_lines)
      ? [`dockerfile_lines in ${LANGGRAPH_PROJECT_FILE}`]
      : []),
  ];
}

/** Whether the agent is started with Python (./pythonAgent.js); `read` as in buildStepsOf. */
export function needsPython(read) {
  try {
    return startsWithPython(
      JSON.parse(new TextDecoder().decode(read(PROJECT_MANIFEST))),
      read,
    );
  } catch {
    return false;
  }
}

/**
 * The packages that a deploy would install: what package.json needs to run,
 * without those the server brings along (EE builds/oss/deps/package-manifest.ts).
 * Empty where there is none or it cannot be read: the server says that better.
 */
export function packagesToInstall(bytes) {
  let json;
  try {
    json = JSON.parse(new TextDecoder().decode(bytes));
  } catch {
    return [];
  }
  const names = [json?.dependencies, json?.optionalDependencies].flatMap(
    (field) =>
      field && typeof field === "object" && !Array.isArray(field)
        ? Object.keys(field)
        : [],
  );
  return [...new Set(names)].filter((name) => !BROUGHT_ALONG.test(name)).sort();
}

/** `omega deploy`'s default deployment name for a project name. */
export function deploymentNameFrom(projectName) {
  const cleaned = String(projectName || "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .replace(/^[^a-z]+/, "");
  return (cleaned === "" ? "omega-project" : cleaned)
    .slice(0, 40)
    .replace(/-+$/, "");
}

async function finish({
  archive,
  tar,
  files,
  excluded,
  manifest,
  packages,
  buildSteps,
  python,
  source,
}) {
  if (archive.length > MAX_BUNDLE_BYTES) {
    throw new BundleError(
      `The bundle is ${formatBytes(archive.length)}; a deployment accepts at most ${formatBytes(MAX_BUNDLE_BYTES)}. A bundle holds source, not data.`,
    );
  }
  const [sha256, contentSha256] = await Promise.all([
    sha256Hex(archive),
    sha256Hex(tar),
  ]);
  return {
    source,
    archive,
    sha256,
    contentSha256,
    size: archive.length,
    files,
    excluded,
    manifest,
    packages,
    buildSteps,
    python,
  };
}

/**
 * Bundle a picked folder. `picked` is a FileList/array from an
 * <input webkitdirectory>: each File's webkitRelativePath starts with the
 * folder's own name, which is dropped so the project file lands at the root.
 */
export async function bundleFolder(picked) {
  const list = Array.from(picked || []);
  if (list.length === 0) throw new BundleError("The folder is empty.");
  const included = [];
  const excluded = [];
  let total = 0;
  for (const file of list) {
    const full = file.webkitRelativePath || file.name;
    const relative = full.split("/").slice(1).join("/") || file.name;
    const reason = exclusionFor(relative);
    if (reason) {
      excluded.push({ path: relative, reason });
      continue;
    }
    total += file.size;
    if (total > MAX_SOURCE_BYTES)
      throw new BundleError(
        "The project is larger than 100 MB without its excluded files; a bundle holds source, not data.",
      );
    included.push({ relative, file });
  }
  if (included.length > MAX_FILES)
    throw new BundleError(`The project has more than ${MAX_FILES} files.`);
  included.sort((a, b) => compareBundlePaths(a.relative, b.relative));
  const projectFile = included.find((item) =>
    PROJECT_FILES.includes(item.relative),
  );
  if (!projectFile) {
    throw new BundleError(
      `This folder has no ${PROJECT_FILES_WORDS} at its top level, so it is not an Omega project. Pick the folder that holds one, or add an ${PROJECT_MANIFEST} that names a JavaScript or TypeScript entry; the sample project shows one.`,
    );
  }
  const entries = await Promise.all(
    included.map(async ({ relative, file }) => ({
      path: relative,
      data: await readBytes(file),
      executable: false,
    })),
  );
  const folderName = (list[0].webkitRelativePath || "").split("/")[0];
  const manifest = projectSummary(
    (name) => entries.find((entry) => entry.path === name)?.data,
    folderName,
  );
  let tar;
  try {
    tar = writeTar(entries);
  } catch (error) {
    if (error instanceof TarError) throw new BundleError(error.message);
    throw error;
  }
  const archive = await gzip(tar);
  return finish({
    archive,
    tar,
    files: entries.map((entry) => ({
      path: entry.path,
      size: entry.data.length,
    })),
    excluded: excluded.sort((a, b) => compareBundlePaths(a.path, b.path)),
    manifest,
    packages: packagesToInstall(
      entries.find((entry) => entry.path === PACKAGE_FILE)?.data,
    ),
    buildSteps: buildStepsOf(
      (name) => entries.find((entry) => entry.path === name)?.data,
    ),
    python: needsPython(
      (name) => entries.find((entry) => entry.path === name)?.data,
    ),
    source: "folder",
  });
}

/** Why a member of another tool's archive is left out ("._x" holds macOS attributes). */
const archiveExclusion = (path) =>
  path.split("/").pop().startsWith("._") ? "system file" : exclusionFor(path);

/** Why a file could not be unpacked, and what to do. */
function unreadable(bytes) {
  if (bytes.length === 0) return `This file is empty. ${PACK_ADVICE}`;
  // The first two bytes of every gzip file.
  if (bytes[0] === 0x1f && bytes[1] === 0x8b)
    return "This .tar.gz is cut off or damaged. Download or pack it again, or choose the project folder instead.";
  return `This file is not a .tar.gz archive. ${PACK_ADVICE}`;
}

/**
 * A .env or key file of the project itself, in any folder. A package in
 * node_modules is published with its files, and may need them to run.
 */
const isSecretFile = (path) => {
  const parts = path.split("/");
  return (
    !parts.includes("node_modules") &&
    fileExclusion(parts[parts.length - 1]) === MAY_HOLD_SECRETS
  );
};

/**
 * The one top folder of an archive, as "name/", when every kept file is in it
 * and a project file is directly in it: `tar -czf project.tar.gz project` and
 * a repository's source download are packed so. "" for any other archive.
 */
function wrappingFolder(members) {
  const kept = members.filter(({ reason }) => !reason).map(({ path }) => path);
  const [first = ""] = kept;
  const folder = first.slice(0, first.indexOf("/") + 1);
  const wraps =
    kept.every((path) => path.startsWith(folder)) &&
    kept.some((path) => PROJECT_FILES.includes(path.slice(folder.length)));
  return wraps ? folder : "";
}

/** An archive's members, with their paths and exclusions as in `folder`. */
const unwrap = (members, folder) =>
  members.map((member) => {
    if (!member.path.startsWith(folder)) return member;
    const path = member.path.slice(folder.length);
    return { ...member, path, reason: archiveExclusion(path) };
  });

/**
 * Check a .tar.gz. One that `omega deploy bundle --out` wrote is sent as it is.
 * One with extra members of another tool is packed again without the files a
 * picked folder leaves out, and one that only holds .env or key files without
 * those: the rest of it is what somebody packed on purpose. One that holds the
 * project in a single top folder is packed again as if that folder was picked.
 */
export async function readBundleArchive(file) {
  if (!file) throw new BundleError("Choose a .tar.gz bundle.");
  if (file.size > MAX_BUNDLE_BYTES) {
    throw new BundleError(
      `The bundle is ${formatBytes(file.size)}; a deployment accepts at most ${formatBytes(MAX_BUNDLE_BYTES)}. Dependencies are not needed in it: pack it with tar --exclude=node_modules --exclude=.git, or choose the project folder.`,
    );
  }
  let archive = await readBytes(file);
  let tar;
  try {
    tar = await gunzip(archive);
  } catch {
    throw new BundleError(unreadable(archive));
  }
  let members;
  let excluded = [];
  try {
    const read = readTar(tar, archiveExclusion);
    const folder = wrappingFolder(read.files);
    members = folder ? unwrap(read.files, folder) : read.files;
    const plain = read.plain && !folder;
    const left = plain
      ? ({ path }) => isSecretFile(path)
      : ({ reason }) => Boolean(reason);
    if (!plain || members.some(left)) {
      excluded = members
        .filter(left)
        .map(({ path, reason }) => ({ path, reason }));
      members = members
        .filter((member) => !left(member))
        .sort((a, b) => compareBundlePaths(a.path, b.path));
      tar = writeTar(members);
      archive = await gzip(tar);
    }
  } catch (error) {
    if (error instanceof TarError) throw new BundleError(error.message);
    throw error;
  }
  const manifest = projectSummary(
    (name) => members.find((m) => m.path === name)?.data,
    null,
  );
  if (!manifest) {
    throw new BundleError(
      `This archive has no ${PROJECT_FILES_WORDS} at its root, so it is not an Omega project bundle. ${PACK_ADVICE}`,
    );
  }
  return finish({
    archive,
    tar,
    files: members.map((m) => ({ path: m.path, size: m.data.length })),
    excluded,
    manifest,
    packages: packagesToInstall(
      members.find((m) => m.path === PACKAGE_FILE)?.data,
    ),
    buildSteps: buildStepsOf(
      (name) => members.find((m) => m.path === name)?.data,
    ),
    python: needsPython((name) => members.find((m) => m.path === name)?.data),
    source: "archive",
  });
}

export function formatBytes(bytes) {
  if (!Number.isFinite(bytes)) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}
