import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const scriptsDir = path.dirname(fileURLToPath(import.meta.url));
const frontendDir = path.resolve(scriptsDir, "..");
const pkgJson = JSON.parse(fs.readFileSync(path.join(frontendDir, "package.json"), "utf8"));
const yarnLock = fs.readFileSync(path.join(frontendDir, "yarn.lock"), "utf8");

function yarnResolvedVersions(pkgName) {
  const escaped = pkgName.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const blockRe = new RegExp(
    `(?:^|,\\s*)"?${escaped}@[^":\\n]+(?:"?)(?:,[^:\\n]*)?:\\n\\s+version "([^"]+)"`,
    "gm",
  );
  const versions = new Set();
  for (const match of yarnLock.matchAll(blockRe)) {
    versions.add(match[1]);
  }
  return [...versions].sort();
}

test("package.json keeps strip-ansi aligned across yarn resolutions and npm overrides", () => {
  assert.equal(pkgJson.resolutions?.["strip-ansi"], "6.0.1");
  assert.equal(pkgJson.overrides?.["strip-ansi"], "6.0.1");
});

test("yarn.lock resolves strip-ansi to the pinned 6.0.1 only", () => {
  assert.deepEqual(yarnResolvedVersions("strip-ansi"), ["6.0.1"]);
});

test("yarn.lock resolves @sentry/react and @sentry-internal/replay to one version each", () => {
  assert.equal(yarnResolvedVersions("@sentry/react").length, 1);
  assert.equal(yarnResolvedVersions("@sentry-internal/replay").length, 1);
});

test("yarn.lock is the only frontend lockfile", () => {
  assert.equal(fs.existsSync(path.join(frontendDir, "package-lock.json")), false);
});
