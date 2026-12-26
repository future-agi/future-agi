import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, it, expect } from "vitest";
import { ESLint, Linter } from "eslint";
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

  it("is on in the lint:ds config, so a new mdi: icon fails lint:ds", async () => {
    const frontendRoot = path.resolve(CURRENT_DIR, "../../..");
    const eslint = new ESLint({
      cwd: frontendRoot,
      useEslintrc: false,
      rulePaths: [path.join(frontendRoot, "scripts/eslint-rules")],
      overrideConfigFile: path.join(frontendRoot, ".eslintrc.ds.cjs"),
    });
    const [result] = await eslint.lintText(
      'export const A = () => <Iconify icon="mdi:history" />;\n',
      { filePath: path.join(frontendRoot, "src/sections/demo/Sample.jsx") },
    );
    const hits = result.messages.filter(
      (m) => m.ruleId === "ds-no-non-solar-icon",
    );
    expect(hits).toHaveLength(1);
    expect(hits[0].severity).toBe(2);
    expect(hits[0].message).toContain("[DS] Non-Solar icon 'mdi:history'");
  });

  it("leaves zero non-Solar icon literals in Datasets & Experiments sections", () => {
    const root = path.resolve(CURRENT_DIR, "../../sections");
    const dirs = [
      "develop",
      "develop-detail",
      "experiment-detail",
      "experiment-detail-classic",
      "task-compare",
    ];
    const offending = [];
    const walk = (dir) => {
      if (!fs.existsSync(dir)) return;
      for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
        const full = path.join(dir, entry.name);
        if (entry.isDirectory()) {
          if (entry.name === "__tests__") continue;
          walk(full);
        } else if (/\.(js|jsx|ts|tsx)$/.test(entry.name)) {
          // Commented-out code never renders, so `//` lines don't count.
          const live = fs
            .readFileSync(full, "utf8")
            .split("\n")
            .filter((line) => !line.trimStart().startsWith("//"));
          if (live.some((line) => /["'](mdi|eva|mingcute):/.test(line))) {
            offending.push(path.relative(root, full));
          }
        }
      }
    };
    for (const d of dirs) walk(path.join(root, d));
    expect(offending).toEqual([]);
  });
});
