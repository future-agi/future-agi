// A deterministic ustar writer and a member walker, in the browser.
//
// It writes exactly the bytes `omega deploy` writes (OSS @omega/agent-server
// src/deploy/tar.ts): POSIX ustar headers with uid/gid 0, no user or group
// names, mtime 0, mode 0644 (0755 when executable), entries in the order
// given, then two zero blocks. The same files therefore give the same
// uncompressed tar, and the same contentSha256, whether the CLI or this page
// bundled them.

const BLOCK = 512;
const encoder = new TextEncoder();
const decoder = new TextDecoder();

export class TarError extends Error {
  constructor(message) {
    super(message);
    this.name = "TarError";
  }
}

const byteLength = (text) => encoder.encode(text).length;

/** ustar keeps a path in `name` (100 bytes) and `prefix` (155 bytes), split at a slash. */
export function splitTarPath(path) {
  if (
    typeof path !== "string" ||
    path === "" ||
    path.startsWith("/") ||
    path.split("/").some((part) => part === "" || part === "." || part === "..")
  ) {
    throw new TarError(
      `A bundle path must be relative and plain: ${JSON.stringify(path)}`,
    );
  }
  if (byteLength(path) <= 100) return { name: path, prefix: "" };
  for (
    let index = path.indexOf("/");
    index !== -1;
    index = path.indexOf("/", index + 1)
  ) {
    const prefix = path.slice(0, index);
    const name = path.slice(index + 1);
    if (byteLength(prefix) <= 155 && byteLength(name) <= 100)
      return { name, prefix };
  }
  throw new TarError(
    `A bundle path is too long for a tar header (255 bytes, a file name 100): ${path}`,
  );
}

function writeText(block, offset, length, text) {
  const bytes = encoder.encode(text);
  block.set(bytes.subarray(0, length), offset);
}

function writeOctal(block, offset, length, value) {
  const digits = value.toString(8);
  if (digits.length > length - 1)
    throw new TarError(`A tar field cannot hold ${value}`);
  writeText(block, offset, length, `${digits.padStart(length - 1, "0")}\0`);
}

function header(entry) {
  const block = new Uint8Array(BLOCK);
  const { name, prefix } = splitTarPath(entry.path);
  writeText(block, 0, 100, name);
  writeOctal(block, 100, 8, entry.executable ? 0o755 : 0o644);
  writeOctal(block, 108, 8, 0);
  writeOctal(block, 116, 8, 0);
  writeOctal(block, 124, 12, entry.data.length);
  writeOctal(block, 136, 12, 0);
  block.fill(0x20, 148, 156);
  block[156] = 0x30; // "0": a regular file
  writeText(block, 257, 6, "ustar\0");
  writeText(block, 263, 2, "00");
  writeText(block, 345, 155, prefix);
  let sum = 0;
  for (const byte of block) sum += byte;
  writeText(block, 148, 8, `${sum.toString(8).padStart(6, "0")}\0 `);
  return block;
}

/**
 * The tar archive of `entries` ({ path, data: Uint8Array, executable }),
 * ending with the two zero blocks.
 */
export function writeTar(entries) {
  let total = BLOCK * 2;
  for (const entry of entries) {
    total += BLOCK + Math.ceil(entry.data.length / BLOCK) * BLOCK;
  }
  const out = new Uint8Array(total);
  let offset = 0;
  for (const entry of entries) {
    out.set(header(entry), offset);
    offset += BLOCK;
    out.set(entry.data, offset);
    offset += Math.ceil(entry.data.length / BLOCK) * BLOCK;
  }
  return out;
}

function readText(block, offset, length) {
  const field = block.subarray(offset, offset + length);
  const end = field.indexOf(0);
  return decoder.decode(field.subarray(0, end === -1 ? field.length : end));
}

function readOctal(block, offset, length) {
  const raw = String.fromCharCode(...block.subarray(offset, offset + length))
    .replace(/\0/g, "")
    .trim();
  if (!/^[0-7]+$/.test(raw)) return undefined;
  const value = Number.parseInt(raw, 8);
  return Number.isSafeInteger(value) ? value : undefined;
}

function checksumOk(block) {
  const stored = readOctal(block, 148, 8);
  if (stored === undefined) return false;
  let sum = 0;
  for (let index = 0; index < BLOCK; index += 1) {
    sum += index >= 148 && index < 156 ? 32 : block[index];
  }
  return sum === stored;
}

/** The records of a pax header ("<length> <key>=<value>\n"), as an object. */
function readPax(data) {
  const records = {};
  let offset = 0;
  while (offset < data.length) {
    const space = data.indexOf(0x20, offset);
    const length = Number(decoder.decode(data.subarray(offset, space)));
    if (space === -1 || !Number.isSafeInteger(length) || length < 5) break;
    const record = decoder.decode(data.subarray(space + 1, offset + length));
    const equals = record.indexOf("=");
    if (equals > 0) {
      records[record.slice(0, equals)] = record
        .slice(equals + 1)
        .replace(/\n$/, "");
    }
    offset += length;
  }
  return records;
}

/**
 * Walk a tar archive the way the control plane checks it: every member is a
 * regular file or a directory at a plain relative path. Returns the regular
 * files as { path, data, executable }. Throws TarError naming the first problem.
 *
 * Common tools add members that carry no project content, which the control
 * plane refuses: `tar -C project .` starts with the folder "./" itself, macOS
 * tar and `git archive` write pax headers, and GNU tar writes long names and
 * long link targets as members. Those are read here and `plain` is false, so
 * the caller packs the files again (writeTar) instead of sending the archive as
 * it came. A file stored with holes in it is refused by its own name: its member
 * holds a map and the pieces, not the file.
 *
 * A path that is in the archive twice (`tar -r` adds a newer copy at the end)
 * is given once, as its last copy: that is the one an unpacked archive has.
 *
 * `leaveOut(path)` gives the reason a path does not belong in a bundle; the
 * member then carries it as `reason`, and may be a link (node_modules/.bin).
 */
export function readTar(tar, leaveOut = () => undefined) {
  const files = [];
  let plain = true;
  let longName = null;
  let holes = false;
  let offset = 0;
  while (offset + BLOCK <= tar.length) {
    const block = tar.subarray(offset, offset + BLOCK);
    if (block.every((byte) => byte === 0)) break;
    if (!checksumOk(block))
      throw new TarError(
        `The archive has a corrupt tar header at byte ${offset}.`,
      );
    const name = readText(block, 0, 100);
    const ustar = String.fromCharCode(...block.subarray(257, 262)) === "ustar";
    const prefix = ustar ? readText(block, 345, 155) : "";
    const path = longName ?? (prefix === "" ? name : `${prefix}/${name}`);
    const size = readOctal(block, 124, 12);
    const type = String.fromCharCode(block[156]);
    let start = offset + BLOCK;
    // GNU tar writes a long map of a file's holes into extra header blocks, each
    // saying whether another follows. The size does not count them.
    let more = type === "S" && block[482] !== 0;
    while (more) {
      more = tar[start + 504] > 0;
      start += BLOCK;
    }
    if (size === undefined || start + size > tar.length)
      throw new TarError(
        `The archive member ${JSON.stringify(path)} is truncated.`,
      );
    const next = start + Math.ceil(size / BLOCK) * BLOCK;
    if (["x", "g", "L", "K"].includes(type)) {
      const data = tar.subarray(start, start + size);
      if (type === "x") {
        const records = readPax(data);
        longName = records["GNU.sparse.name"] ?? records.path ?? null;
        holes = Object.keys(records).some((key) =>
          key.startsWith("GNU.sparse."),
        );
      }
      // "K" is a long link target. It stands before or after the name ("L").
      if (type === "L") longName = readText(data, 0, data.length);
      plain = false;
      offset = next;
      continue;
    }
    const withHoles = holes || type === "S";
    longName = null;
    holes = false;
    if (type === "5" && /^\.\/*$/.test(path)) {
      plain = false;
      offset = next;
      continue;
    }
    const trimmed = path.replace(/\/+$/, "").replace(/^\.\//, "");
    if (
      trimmed === "" ||
      path.startsWith("/") ||
      path.includes("\\") ||
      trimmed
        .split("/")
        .some((part) => part === "" || part === "." || part === "..")
    ) {
      throw new TarError(
        `The archive member ${JSON.stringify(path.slice(0, 200))} is not a plain relative path.`,
      );
    }
    const reason = leaveOut(trimmed);
    if (withHoles && !reason)
      throw new TarError(
        `${JSON.stringify(trimmed)} is stored in this archive as a file with holes (sparse), which can't be read here. Choose the project folder instead of an archive.`,
      );
    if (type === "0" || type === "\0") {
      files.push({
        path: trimmed,
        data: tar.subarray(start, start + size),
        executable: ((readOctal(block, 100, 8) ?? 0) & 0o111) !== 0,
        reason,
      });
    } else if (type !== "5" && reason) {
      plain = false;
    } else if (type !== "5") {
      throw new TarError(
        `The archive member ${JSON.stringify(path)} is a link or special file; a bundle holds only files and folders.`,
      );
    }
    offset = next;
  }
  const last = new Map(files.map((file) => [file.path, file]));
  return { files: [...last.values()], plain };
}

/** Only the files of an archive (see readTar). */
export const readTarMembers = (tar) => readTar(tar).files;
