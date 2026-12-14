import { describe, expect, it } from "vitest";
import { endpoints } from "src/utils/axios";
import dashboardSrc from "../dashboard.jsx?raw";

describe("Develop V2 endpoints and routes (F3/F4/F5)", () => {
  it("exposes datasetRuns, versions, splits, datasetRows, r2, r3, w5, w9, and experiment.schedule", () => {
    expect(endpoints.develop.datasetRuns.list("ds-1")).toContain("/model-hub/datasets/ds-1/runs/");
    expect(endpoints.develop.datasetRuns.results("ds-1")).toContain("/model-hub/datasets/ds-1/results/");
    expect(endpoints.develop.versions.list("ds-1")).toContain("/model-hub/datasets/ds-1/versions/");
    expect(endpoints.develop.versions.table("ds-1", "v-1")).toContain("/model-hub/datasets/ds-1/versions/v-1/table/");
    expect(endpoints.develop.splits.list("ds-1")).toContain("/model-hub/datasets/ds-1/splits/");
    expect(endpoints.develop.datasetRows.runs("ds-1", "r-1")).toContain("/model-hub/datasets/ds-1/rows/r-1/runs/");
    expect(endpoints.develop.r2.iterate("exp-1")).toContain("/model-hub/experiments/v2/exp-1/runs/");
    expect(endpoints.develop.w5.leaderboards).toContain("/model-hub/leaderboards/");
    expect(endpoints.develop.w9.datasetsQuery).toContain("/model-hub/datasets/query/");
    expect(endpoints.develop.experiment.schedule("exp-1")).toContain("/model-hub/experiments/v2/exp-1/schedule/");
  });

  it("registers all 6 Develop V2 pages in dashboard routes", () => {
    for (const name of [
      "DatasetCompare",
      "DatasetReview",
      "TaskCompare",
      "Leaderboards",
      "ExperimentMatrix",
      "ExperimentPaths",
    ]) {
      expect(dashboardSrc).toContain(`import("src/pages/dashboard/Develop/${name}")`);
      expect(dashboardSrc).toContain(`<${name} />`);
    }
  });
});
