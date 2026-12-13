import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { cwd } from "node:process";
import { describe, expect, it } from "vitest";

// frontend-base (Dockerfile.base) is a digest-pinned image whose node_modules
// come from the package.json and yarn.lock it was published from. The app
// image must not depend on it being republished: every stage built on
// NODE_IMAGE installs this commit's lockfile before it builds or serves.
const dockerfileSource = readFileSync(resolve(cwd(), "Dockerfile"), "utf8");

// Dockerfile instructions, one per entry. Comment lines go first, as Docker
// drops them even inside a continued instruction; then continuations join.
const instructions = dockerfileSource
  .split("\n")
  .filter((line) => !line.trim().startsWith("#"))
  .join("\n")
  .replace(/\\\n/g, " ")
  .split("\n")
  .map((line) => line.trim())
  .filter(Boolean);

// The instructions of each stage built FROM ${NODE_IMAGE}, keyed by stage name.
function nodeStages() {
  const stages = {};
  let current = null;
  for (const line of instructions) {
    const from = line.match(/^FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?/i);
    if (from) {
      current = from[1] === "${NODE_IMAGE}" ? (from[2] ?? "(unnamed)") : null;
      if (current) stages[current] = [];
    } else if (current) {
      stages[current].push(line);
    }
  }
  return stages;
}

const indexOf = (lines, pattern) =>
  lines.findIndex((line) => pattern.test(line));

const COPIES_MANIFESTS = /^COPY\s+(?=.*\bpackage\.json\b)(?=.*\byarn\.lock\b)/;
// The flag must be an argument of that yarn install, not of a later command
// in the chain nor inside a shell comment.
const FROZEN_INSTALL =
  /^RUN\s+[^#]*\byarn install\b[^&;|#]*--frozen-lockfile\b/;

describe("frontend image dependencies", () => {
  const stages = nodeStages();

  it("builds the build and dev stages on NODE_IMAGE", () => {
    expect(Object.keys(stages).sort()).toEqual(["build", "dev"]);
  });

  it.each(["build", "dev"])(
    "%s stage installs the committed yarn.lock with --frozen-lockfile",
    (stage) => {
      const lines = stages[stage];
      const copy = indexOf(lines, COPIES_MANIFESTS);
      const install = indexOf(lines, FROZEN_INSTALL);
      expect(copy, `${stage}: COPY package.json yarn.lock`).toBeGreaterThan(
        -1,
      );
      expect(
        install,
        `${stage}: RUN yarn install --frozen-lockfile`,
      ).toBeGreaterThan(copy);
    },
  );

  it("build stage installs before yarn build", () => {
    const lines = stages.build;
    const install = indexOf(lines, FROZEN_INSTALL);
    const build = indexOf(lines, /^RUN\s+yarn build\b/);
    expect(build).toBeGreaterThan(-1);
    expect(install).toBeGreaterThan(-1);
    expect(install).toBeLessThan(build);
  });

  it("dev stage installs before its CMD", () => {
    const lines = stages.dev;
    const install = indexOf(lines, FROZEN_INSTALL);
    const cmd = indexOf(lines, /^CMD\b/);
    expect(cmd).toBeGreaterThan(-1);
    expect(install).toBeGreaterThan(-1);
    expect(install).toBeLessThan(cmd);
  });
});
