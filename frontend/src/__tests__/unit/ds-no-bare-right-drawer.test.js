/* eslint-env node */
import path from "node:path";
import { createRequire } from "node:module";
import { ESLint, RuleTester } from "eslint";
import { describe, expect, it } from "vitest";

const require = createRequire(import.meta.url);
const frontendRoot = process.cwd();
const rulesDir = path.join(frontendRoot, "scripts/eslint-rules");
const rule = require(path.join(rulesDir, "ds-no-bare-right-drawer.js"));
const baseline = require(path.join(rulesDir, "right-drawer-baseline.cjs"));

RuleTester.describe = describe;
RuleTester.it = it;
const tester = new RuleTester({
  parserOptions: {
    ecmaVersion: "latest",
    sourceType: "module",
    ecmaFeatures: { jsx: true },
  },
});
const error = [{ messageId: "bare" }];

tester.run("ds-no-bare-right-drawer", rule, {
  valid: [
    // Bottom sheets and left rails stay on MUI Drawer.
    'import { Drawer } from "@mui/material"; <Drawer anchor="bottom" open />;',
    'import { Drawer } from "@mui/material"; <Drawer anchor="left" open />;',
    // No anchor is MUI's default, left.
    'import { Drawer } from "@mui/material"; <Drawer open />;',
    // Not MUI's Drawer.
    'import Drawer from "src/components/side-drawer"; <Drawer anchor="right" />;',
    'import { Drawer } from "vaul"; <Drawer anchor="right" />;',
    'import SideDrawer from "src/components/side-drawer"; <SideDrawer size="md" open />;',
  ],
  invalid: [
    {
      code: 'import { Drawer } from "@mui/material"; <Drawer anchor="right" open />;',
      errors: error,
    },
    {
      code: 'import { Drawer as D } from "@mui/material"; <D anchor={"right"} />;',
      errors: error,
    },
    {
      code: 'import Drawer from "@mui/material/Drawer"; <Drawer anchor="right" />;',
      errors: error,
    },
    {
      code: 'import * as Mui from "@mui/material"; <Mui.Drawer anchor="right" />;',
      errors: error,
    },
    {
      code: 'import { Drawer } from "@mui/material"; <Drawer anchor={wide ? "right" : "bottom"} />;',
      errors: error,
    },
    {
      code: 'import { Drawer } from "@mui/material"; <Drawer anchor={side} />;',
      errors: error,
    },
    {
      code: 'import { Drawer } from "@mui/material"; <Drawer open\n  anchor="right" />;',
      errors: [{ messageId: "bare", line: 2 }],
    },
  ],
});

const lintDs = () =>
  new ESLint({
    cwd: frontendRoot,
    useEslintrc: false,
    rulePaths: [rulesDir],
    overrideConfigFile: path.join(frontendRoot, ".eslintrc.ds.cjs"),
    overrideConfig: {
      rules: { "no-restricted-syntax": "off", "no-restricted-imports": "off" },
    },
  });

describe("right-drawer baseline", () => {
  it("is sorted and has no duplicates", () => {
    expect([...new Set(baseline)].sort()).toEqual(baseline);
  });

  it("flags a new raw right Drawer outside the baseline", async () => {
    const [result] = await lintDs().lintText(
      'import { Drawer } from "@mui/material";\nexport const X = () => <Drawer anchor="right" open />;\n',
      { filePath: path.join(frontendRoot, "src/sections/evals/NewDrawer.jsx") },
    );
    expect(result.messages.map((m) => m.ruleId)).toContain(
      "ds-no-bare-right-drawer",
    );
  });

  it("only shrinks: every listed file still has a raw right Drawer", async () => {
    // Lint the baseline files with the rule on; a migrated file must leave the list.
    const eslint = new ESLint({
      cwd: frontendRoot,
      useEslintrc: false,
      rulePaths: [rulesDir],
      overrideConfig: {
        parserOptions: {
          ecmaVersion: "latest",
          sourceType: "module",
          ecmaFeatures: { jsx: true },
        },
        overrides: [
          {
            files: ["**/*.ts", "**/*.tsx"],
            parser: "@typescript-eslint/parser",
          },
        ],
        rules: { "ds-no-bare-right-drawer": "error" },
      },
    });
    const results = await eslint.lintFiles(
      baseline.map((f) => path.join(frontendRoot, f)),
    );
    const clean = results
      .filter(
        (r) => !r.messages.some((m) => m.ruleId === "ds-no-bare-right-drawer"),
      )
      .map((r) => path.relative(frontendRoot, r.filePath));
    expect(clean).toEqual([]);
  }, 120000);

  it("the migrated eval drawers use SideDrawer and pass the rule", async () => {
    const files = [
      "src/sections/experiment-detail/ExperimentData/ManageExperimentEvalsDrawer.jsx",
      "src/sections/common/EvalPicker/EvalPickerDrawer.jsx",
      "src/sections/common/EvaluationDrawer/CreateEvaluationGroupDrawer.jsx",
    ];
    for (const f of files) expect(baseline).not.toContain(f);
    const results = await lintDs().lintFiles(
      files.map((f) => path.join(frontendRoot, f)),
    );
    for (const r of results) {
      expect(
        r.messages.filter((m) => m.ruleId === "ds-no-bare-right-drawer"),
      ).toEqual([]);
    }
  }, 60000);
});
