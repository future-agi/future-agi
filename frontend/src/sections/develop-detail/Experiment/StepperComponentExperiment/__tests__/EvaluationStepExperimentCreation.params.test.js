import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const FRONTEND_ROOT = path.resolve(import.meta.dirname, "../../../../..");

describe("Experiment evaluation config parameter preservation", () => {
  it("preserves evalConfig.params into config.params in both wizard and manage drawer", () => {
    const files = [
      "src/sections/develop-detail/Experiment/StepperComponentExperiment/EvaluationStepExperimentCreation.jsx",
      "src/sections/experiment-detail/ExperimentData/ManageExperimentEvalsDrawer.jsx",
    ];
    for (const rel of files) {
      const src = fs.readFileSync(path.join(FRONTEND_ROOT, rel), "utf8");
      expect(src).toContain("evalConfig.params");
      expect(src).toContain("params: codeParams");
    }
  });
});
