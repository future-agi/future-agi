import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, it, expect } from "vitest";
import { Linter } from "eslint";
import rule from "../../../scripts/eslint-rules/ds-no-non-solar-icon.js";

const CURRENT_DIR = path.dirname(fileURLToPath(import.meta.url));

const linter = new Linter();
linter.defineRule("ds-no-non-solar-icon", rule);

const lint = (code) =>
  linter.verify(code, {
    parserOptions: {
      ecmaVersion: 2022,
      sourceType: "module",
      ecmaFeatures: { jsx: true },
    },
    rules: {
      "ds-no-non-solar-icon": "error",
    },
  });

describe("ds-no-non-solar-icon ESLint rule", () => {
  it("rejects mdi, eva, and mingcute icons in JSX and config objects", () => {
    const cases = [
      '<Iconify icon="mdi:plus" />',
      '<Iconify icon={active ? "eva:chevron-up-fill" : "solar:alt-arrow-down-linear"} />',
      '<Iconify icon="mingcute:close-line" />',
      'const item = { icon: "mdi:hexagon-outline" };',
      'const item = { iconify: "mdi:api" };',
    ];
    for (const code of cases) {
      const messages = lint(code);
      expect(messages.length, code).toBeGreaterThan(0);
      expect(messages[0].message).toContain("[DS] Non-Solar icon");
    }
  });

  it("allows solar icons and non-icon strings", () => {
    const cases = [
      '<Iconify icon="solar:add-linear" />',
      'const item = { icon: "solar:code-linear", label: "mdi: not an icon prop" };',
    ];
    for (const code of cases) {
      expect(lint(code), code).toEqual([]);
    }
  });

  it("leaves zero non-Solar icon literals in Datasets & Experiments sections", () => {
    const root = path.resolve(CURRENT_DIR, "../../sections");
    const dirs = ["develop", "develop-detail"];
    const offending = [];
    const walk = (dir) => {
      if (!fs.existsSync(dir)) return;
      for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
        const full = path.join(dir, entry.name);
        if (entry.isDirectory()) {
          if (entry.name === "__tests__") continue;
          walk(full);
        } else if (/\.(js|jsx|ts|tsx)$/.test(entry.name)) {
          const text = fs.readFileSync(full, "utf8");
          if (/["'](mdi|eva|mingcute):/.test(text)) {
            offending.push(path.relative(root, full));
          }
        }
      }
    };
    for (const d of dirs) walk(path.join(root, d));
    expect(offending).toEqual([]);
  });
});
