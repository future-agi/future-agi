/* eslint-env node */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

// The app runs on quill 2 only. react-quill pulled quill 1.3.7 (and
// quill-delta 3) into the lockfile; this keeps them from coming back.

const scriptsDir = path.dirname(fileURLToPath(import.meta.url));
const yarnLockPath = path.resolve(scriptsDir, "../yarn.lock");

// yarn v1 entries: an unindented header of comma-separated specs ending in
// ":", then an indented `version "x.y.z"` line. Headers can list several
// specs, e.g. `quill@^2.0.2, quill@^2.0.3:`.
function lockEntries(text) {
  const entries = [];
  let current = null;
  for (const line of text.split(/\r?\n/)) {
    if (/^[^\s#].*:$/.test(line)) {
      const specs = line
        .slice(0, -1)
        .split(/,\s*/)
        .map((spec) => spec.trim().replace(/^"|"$/g, ""));
      current = { specs, version: null };
      entries.push(current);
    } else if (current && current.version === null) {
      const match = line.match(/^\s+version\s+"?([^"\s]+)"?\s*$/);
      if (match) current.version = match[1];
    }
  }
  return entries;
}

function packageName(spec) {
  const at = spec.lastIndexOf("@");
  return at > 0 ? spec.slice(0, at) : spec;
}

function specRange(spec) {
  const at = spec.lastIndexOf("@");
  return at > 0 ? spec.slice(at + 1) : "";
}

const major = (value) => (value || "").replace(/^[\^~=v]+/, "").split(".")[0];

// Matches the package name exactly, so `@types/quill@^1.3.10` is not quill.
function forbiddenSpecs(entry) {
  return entry.specs.filter((spec) => {
    const name = packageName(spec);
    if (name === "react-quill") return true;
    if (name === "quill") {
      return major(specRange(spec)) === "1" || major(entry.version) === "1";
    }
    if (name === "quill-delta") {
      return major(specRange(spec)) === "3" || major(entry.version) === "3";
    }
    return false;
  });
}

function findForbidden(text) {
  return lockEntries(text).flatMap(forbiddenSpecs);
}

test("the matcher flags quill 1, react-quill and quill-delta 3 entries only", () => {
  const sample = [
    "# yarn lockfile v1",
    "",
    '"@types/quill@^1.3.10":',
    '  version "1.3.10"',
    "",
    "quill-delta@^3.6.2:",
    '  version "3.6.3"',
    "",
    "quill-delta@^5.1.0:",
    '  version "5.1.0"',
    "",
    "quill-mention@^6.1.1:",
    '  version "6.1.1"',
    "",
    "quill@^1.3.7:",
    '  version "1.3.7"',
    "",
    "quill@^2.0.2, quill@^2.0.3:",
    '  version "2.0.3"',
    "",
    '"quill@*", quill@^2.0.0:',
    '  version "1.3.7"',
    "",
    "react-quill@^2.0.0:",
    '  version "2.0.0"',
    "",
  ].join("\n");
  assert.deepEqual(findForbidden(sample), [
    "quill-delta@^3.6.2",
    "quill@^1.3.7",
    "quill@*",
    "quill@^2.0.0",
    "react-quill@^2.0.0",
  ]);
});

test("frontend/yarn.lock has no quill 1, react-quill or quill-delta 3 entry", () => {
  const text = fs.readFileSync(yarnLockPath, "utf8");
  assert.deepEqual(findForbidden(text), []);
});

// npm's lockfile is not used to build, but dependency scanners read it, so it
// must not keep the removed packages either.
const npmLockPath = path.resolve(scriptsDir, "../package-lock.json");

function npmForbidden(lock) {
  return Object.entries(lock.packages || {})
    .filter(([key, entry]) => {
      const name = key.slice(key.lastIndexOf("node_modules/") + "node_modules/".length);
      if (!key) return false;
      if (name === "react-quill") return true;
      if (name === "quill") return major(entry.version) === "1";
      if (name === "quill-delta") return major(entry.version) === "3";
      return false;
    })
    .map(([key, entry]) => `${key}@${entry.version}`);
}

test("the npm matcher flags nested and top-level quill 1 and react-quill", () => {
  const sample = {
    packages: {
      "": { dependencies: { quill: "^2.0.3" } },
      "node_modules/quill": { version: "2.0.3" },
      "node_modules/@types/quill": { version: "1.3.10" },
      "node_modules/react-quill": { version: "2.0.0" },
      "node_modules/react-quill/node_modules/quill": { version: "1.3.7" },
      "node_modules/x/node_modules/quill-delta": { version: "3.6.3" },
    },
  };
  assert.deepEqual(npmForbidden(sample), [
    "node_modules/react-quill@2.0.0",
    "node_modules/react-quill/node_modules/quill@1.3.7",
    "node_modules/x/node_modules/quill-delta@3.6.3",
  ]);
});

test("frontend/package-lock.json has no quill 1, react-quill or quill-delta 3 package", () => {
  const lock = JSON.parse(fs.readFileSync(npmLockPath, "utf8"));
  assert.deepEqual(npmForbidden(lock), []);
  assert.equal(lock.packages[""].dependencies?.["react-quill"], undefined);
});
