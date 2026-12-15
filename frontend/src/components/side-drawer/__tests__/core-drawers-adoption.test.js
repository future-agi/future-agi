import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, it, expect } from "vitest";

const CURRENT_DIR = path.dirname(fileURLToPath(import.meta.url));
const FRONTEND_ROOT = path.resolve(CURRENT_DIR, "../../../..");

const MIGRATED_DRAWERS = [
  "src/sections/evals/EvalPlayground/EvalPlayground.jsx",
  "src/sections/evals/AddDatasetDrawer/AddDatasetDrawer.jsx",
  "src/sections/evals/EachEvalsView/EachEvalsView.jsx",
  "src/sections/workbench/createPrompt/Evaluation/AddEvalsComparison.jsx",
  "src/sections/develop-detail/Evaluation/RunEvaluation.jsx",
  "src/sections/develop-detail/Evaluation/RunCompareEvaluation.jsx",
  "src/sections/develop-detail/Annotations/RunAnnotations.jsx",
  "src/sections/develop-detail/AddColumn/AddColumnApiCall/AddColumnApiCall.jsx",
  "src/sections/develop-detail/AddColumn/ExecuteCode/ExecuteCode.jsx",
  "src/sections/develop-detail/AddColumn/Retrieval/Retrieval.jsx",
  "src/sections/develop-detail/AddColumn/ExtractJsonKey/ExtractJsonKey.jsx",
  "src/sections/evals/Groups/AddGroupDrawer.jsx",
  "src/sections/experiment-detail/ExperimentData/ManageExperimentEvalsDrawer.jsx",
  "src/sections/common/EvalPicker/EvalPickerDrawer.jsx",
  "src/sections/projects/Insights/ExamplePanel.jsx",
  "src/sections/project-detail/CompareDrawer2/AnnotateRunDrawer.jsx",
  "src/sections/prompt/NewPrompt/TopMenuOptions/Variables.jsx",
];

describe("Core right-side drawers use shared SideDrawer", () => {
  it.each(MIGRATED_DRAWERS)(
    "%s uses SideDrawer with no raw MUI Drawer or vw widths",
    (relPath) => {
      const content = fs.readFileSync(path.join(FRONTEND_ROOT, relPath), "utf8");
      expect(content).toContain("src/components/side-drawer");
      expect(content).toContain("<SideDrawer");
      expect(content).not.toMatch(/<Drawer\b/);
      expect(content).not.toMatch(/width:\s*["']\d+vw["']/);
    },
  );
});
