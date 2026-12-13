import { existsSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

const require = createRequire(import.meta.url);
const root = process.cwd();
const carryover = require(
  join(root, "scripts/eslint-rules/ds-release-carryover.cjs"),
);
const config = require(join(root, ".eslintrc.ds.cjs"));

// The list only shrinks as screens are migrated.
const MAX_CARRYOVER_FILES = 175;

describe("design-system release carry-over list", () => {
  it("names existing source files, each once", () => {
    expect(carryover.length).toBeGreaterThan(0);
    expect(carryover.length).toBeLessThanOrEqual(MAX_CARRYOVER_FILES);
    expect(new Set(carryover).size).toBe(carryover.length);
    for (const file of carryover) {
      expect(file).toMatch(/^src\/.+\.(js|jsx|ts|tsx)$/);
      // Exact paths only: no glob, brace or extglob characters.
      expect(file).not.toMatch(/[*?{}[\]!()+@]/);
      expect(existsSync(join(root, file)), file).toBe(true);
    }
  });

  it("turns off only the icon, dialog and style checks for those files", () => {
    const override = config.overrides.find(
      ({ files }) => files === carryover,
    );
    expect(override).toBeDefined();
    expect(override.rules).toEqual({
      "ds-no-non-solar-icon": "off",
      "ds-no-bare-dialog": "off",
      "no-restricted-syntax": "off",
    });
    expect(config.rules["ds-no-non-solar-icon"]).toBe("error");
    expect(config.rules["ds-no-bare-dialog"]).toBe("error");
    expect(config.rules["no-restricted-syntax"][0]).toBe("error");
  });
});
