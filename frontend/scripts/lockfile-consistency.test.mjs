import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const scriptsDir = path.dirname(fileURLToPath(import.meta.url));
const frontendDir = path.resolve(scriptsDir, "..");
const pkgJson = JSON.parse(fs.readFileSync(path.join(frontendDir, "package.json"), "utf8"));
const npmLock = JSON.parse(fs.readFileSync(path.join(frontendDir, "package-lock.json"), "utf8"));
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

function npmResolvedVersions(pkgName) {
  const versions = new Set();
  for (const [key, entry] of Object.entries(npmLock.packages || {})) {
    if (!key) continue;
    if (key === `node_modules/${pkgName}` || key.endsWith(`/node_modules/${pkgName}`)) {
      if (entry?.version) versions.add(entry.version);
    }
  }
  return [...versions].sort();
}

test("package.json keeps strip-ansi aligned across yarn resolutions and npm overrides", () => {
  assert.equal(pkgJson.resolutions?.["strip-ansi"], "6.0.1");
  assert.equal(pkgJson.overrides?.["strip-ansi"], "6.0.1");
});

test("yarn.lock and package-lock.json resolve strip-ansi identically", () => {
  assert.deepEqual(yarnResolvedVersions("strip-ansi"), ["6.0.1"]);
  assert.deepEqual(npmResolvedVersions("strip-ansi"), ["6.0.1"]);
});

test("yarn.lock and package-lock.json resolve @sentry/react and @sentry-internal/replay identically", () => {
  assert.deepEqual(npmResolvedVersions("@sentry/react"), yarnResolvedVersions("@sentry/react"));
  assert.deepEqual(
    npmResolvedVersions("@sentry-internal/replay"),
    yarnResolvedVersions("@sentry-internal/replay"),
  );
});
