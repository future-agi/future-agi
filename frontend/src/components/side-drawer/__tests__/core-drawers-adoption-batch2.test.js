/* eslint-env node */
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const FRONTEND_ROOT = path.resolve(process.cwd());

const MIGRATED_BATCH_2_DRAWERS = [
  "src/components/CallLogsDetailDrawer/CallDetailLogs/LogDetailDrawer.jsx",
  "src/components/CallLogsDetailDrawer/CallLogsDetailDrawer.jsx",
  "src/components/GeneratePromptDrawer/GeneratePromptDrawer.jsx",
  "src/components/ImprovePromptDrawer/ImprovePromptDrawer.jsx",
  "src/components/traceDetail/TraceDetailDrawerV2.jsx",
  "src/components/traceDetail/TraceDetailPanel.jsx",
  "src/components/traceDetailDrawer/AddLabelDrawer.jsx",
  "src/components/traceDetailDrawer/AnnotateDrawer.jsx",
  "src/components/traceDetailDrawer/add-annotations-drawer.jsx",
  "src/components/traceDetailDrawer/addToDataset/add-dataset.jsx",
  "src/components/traceDetailDrawer/trace-detail-drawer.jsx",
  "src/sections/projects/SessionsView/ReplaySessions/ReplaySessions.jsx",
  "src/sections/projects/TracesDrawer/TracesDrawer.jsx",
  "src/sections/prompt/NewPrompt/Menubar/LeftMenu.jsx",
  "src/sections/prompt/NewPrompt/Menubar/RightMenu.jsx",
  "src/sections/prompt/NewPrompt/TopMenuOptions/RunEvaluationsPrompt.jsx",
  "src/sections/prompt/PromptBox/InputPromptBoxV3.jsx",
  "src/sections/prompt/PromtSidebar/PromptRightSidebar.jsx",
  "src/sections/workbench/ChoosePromptTemplateDrawer.jsx",
  "src/sections/projects/Insights/ExamplePanel.jsx",
  "src/sections/project/NewProject/NewProjectDrawer.jsx",
  "src/sections/project-detail/CompareDrawer2/AnnotateRunDrawer.jsx",
  "src/sections/project-detail/CompareDrawer2/CompareDrawer.jsx",
  "src/sections/project/ChooseWinner/ChooseProjectExperimentWinnerDrawer.jsx",
];

describe("Prompts and Observe right drawers use shared SideDrawer", () => {
  it.each(MIGRATED_BATCH_2_DRAWERS)(
    "%s imports shared SideDrawer and renders no bare <Drawer>",
    (relPath) => {
      const fullPath = path.join(FRONTEND_ROOT, relPath);
      const source = fs.readFileSync(fullPath, "utf8");
      expect(source).toContain('from "src/components/side-drawer"');
      expect(source).not.toMatch(/<Drawer\b/);
    },
  );
});
