/* eslint-env node */
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const FRONTEND_ROOT = path.resolve(process.cwd());

const MIGRATED_CORE_DRAWERS = [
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
  "src/sections/knowledge-base/CreateKnowledgeBase/CreateKnowledgeBaseDrawer.jsx",
  "src/sections/common/Leaderboards/LeaderboardRunDrawer.jsx",
  "src/sections/experiment-detail/ExperimentData/ExperimentDetailDrawer.jsx",
  "src/sections/experiment-detail/ExperimentSummary/ChooseWinnerDrawer.jsx",
  "src/sections/evals/components/EvalGroundTruthTab.jsx",
  "src/sections/common/EvaluationDrawer/EditCustomEvals.jsx",
  "src/sections/common/EvalsTasks/EditTaskDrawer/EditTaskDrawerV2.jsx",
  "src/sections/common/EvalsTasks/NewTaskDrawer/NewTaskDrawerV2.jsx",
  "src/components/run-tests/EvaluationSelectionDialog.jsx",
  "src/sections/develop/AddRowDrawer/CreateSyntheticData.jsx",
  "src/sections/develop/AddRowDrawer/EditSyntheticData/SyntheticSummaryDrawer.jsx",
  "src/sections/develop-detail/AddColumn/Classification/Classification.jsx",
  "src/sections/develop-detail/AddColumn/ConditionalNode/ConditionalNode.jsx",
  "src/sections/develop-detail/AddColumn/ConditionalNode/ConditionalNodeV2.jsx",
  "src/sections/develop-detail/AddColumn/ExtractEntities/ExtractEntities.jsx",
  "src/sections/develop-detail/Annotations/ConfigureAnnotations.jsx",
  "src/sections/develop-detail/DataTab/AddEvaluationFeeback/AddEvaluationFeeback.jsx",
  "src/sections/develop-detail/DataTab/ChooseWinnerInCompareData.jsx",
  "src/sections/develop-detail/DataTab/CompareDatasetDetailDrawer/CompareDatasetDetailDrawer.jsx",
  "src/sections/develop-detail/DataTab/DoubleClickEditCell/EditPersona.jsx",
  "src/components/VariableDrawer/ImportDataset/ImportDatasetDrawer.jsx",
  "src/components/VariableDrawer/VariableDrawer.jsx",
  "src/sections/prompt/NewPrompt/TopMenuOptions/Variables.jsx",
];

describe("Core drawer adoption of shared SideDrawer (OME-1755)", () => {
  it.each(MIGRATED_CORE_DRAWERS)(
    "%s imports shared SideDrawer and renders no bare <Drawer>",
    (relPath) => {
      const fullPath = path.join(FRONTEND_ROOT, relPath);
      const source = fs.readFileSync(fullPath, "utf8");
      expect(source).toContain('from "src/components/side-drawer"');
      expect(source).not.toMatch(/<Drawer\b/);
    },
  );
});
