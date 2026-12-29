/* eslint-env node */
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const FRONTEND_ROOT = path.resolve(process.cwd());

const MIGRATED_RESIDUAL_DRAWERS = [
  "src/sections/experiment-detail/ExperimentData/ManageExperimentEvalsDrawer.jsx",
  "src/sections/common/EvalPicker/EvalPickerDrawer.jsx",
  "src/sections/common/EvaluationDrawer/CreateEvaluationGroupDrawer.jsx",
  "src/sections/evals/Groups/AddGroupDrawer.jsx",
];

describe("OME-1755 residual drawers use shared SideDrawer", () => {
  it.each(MIGRATED_RESIDUAL_DRAWERS)(
    "%s imports shared SideDrawer and renders no bare <Drawer>",
    (relPath) => {
      const fullPath = path.join(FRONTEND_ROOT, relPath);
      const source = fs.readFileSync(fullPath, "utf8");
      expect(source).toContain('from "src/components/side-drawer"');
      expect(source).not.toMatch(/<Drawer\b/);
    },
  );
});
