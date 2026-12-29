import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

// Zod 4 ignores the v3 create params and has no ZodError.errors; these
// patterns compile but silently drop custom messages or throw at runtime.
const SELF = fileURLToPath(import.meta.url);
const SRC = path.resolve(path.dirname(SELF), "../..");
const BANNED = [
  /\b(required_error|invalid_type_error)\s*:/,
  /\berrorMap\s*:/,
  /\b(zodError|ZodError)\.errors\b/,
];
// In files that use zod, `x.errors[...]` is almost always a ZodError read.
// `validationResult` is the workflow validator's own { errors } result.
const IMPORTS_ZOD = /from ["']zod["']/;
const ZOD_ERRORS_INDEX = /(?<!validationResult)\.errors(\?\.)?\[/;

const walk = (dir) =>
  fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      return entry.name === "node_modules" ? [] : walk(full);
    }
    return /\.(jsx?|tsx?|mjs)$/.test(entry.name) ? [full] : [];
  });

describe("Zod v4 params guard", () => {
  it("has no Zod v3-only params or ZodError.errors reads under src", () => {
    const offenders = walk(SRC)
      .filter((file) => path.resolve(file) !== SELF)
      .flatMap((file) => {
        const text = fs.readFileSync(file, "utf8");
        const rules = IMPORTS_ZOD.test(text)
          ? [...BANNED, ZOD_ERRORS_INDEX]
          : BANNED;
        return text
          .split("\n")
          .map((line, index) => ({ line, index }))
          .filter(({ line }) => rules.some((re) => re.test(line)))
          .map(
            ({ line, index }) =>
              `${path.relative(SRC, file)}:${index + 1}: ${line.trim()}`,
          );
      });
    expect(offenders).toEqual([]);
  });
});
