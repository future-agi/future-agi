import { matchRoutes } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { endpoints } from "src/utils/axios";
import { dashboardRoutes } from "../dashboard";
import dashboardSrc from "../dashboard.jsx?raw";

describe("Develop V2 endpoints and routes (F3/F4/F5)", () => {
  it("exposes datasetRuns, versions, splits, datasetRows, r2, w5, w9, and experiment.schedule", () => {
    expect(endpoints.develop.datasetRuns.list("ds-1")).toContain(
      "/model-hub/datasets/ds-1/runs/",
    );
    expect(endpoints.develop.datasetRuns.results("ds-1")).toContain(
      "/model-hub/datasets/ds-1/results/",
    );
    expect(endpoints.develop.versions.list("ds-1")).toContain(
      "/model-hub/datasets/ds-1/versions/",
    );
    expect(endpoints.develop.versions.table("ds-1", "v-1")).toContain(
      "/model-hub/datasets/ds-1/versions/v-1/table/",
    );
    expect(endpoints.develop.splits.list("ds-1")).toContain(
      "/model-hub/datasets/ds-1/splits/",
    );
    expect(endpoints.develop.datasetRows.runs("ds-1", "r-1")).toContain(
      "/model-hub/datasets/ds-1/rows/r-1/runs/",
    );
    expect(endpoints.develop.r2.imports).toContain(
      "/model-hub/datasets/imports/",
    );
    expect(endpoints.develop.r2.importSources("ds-1")).toContain(
      "/model-hub/datasets/ds-1/sources/",
    );
    expect(endpoints.develop.w5.leaderboards).toContain(
      "/model-hub/leaderboards/",
    );
    expect(endpoints.develop.w9.datasetsQuery).toContain(
      "/model-hub/datasets/query/",
    );
    expect(endpoints.develop.experiment.schedule("exp-1")).toContain(
      "/model-hub/experiments/v2/exp-1/schedule/",
    );
  });

  it("registers all 6 Develop V2 pages and NativeCompareIndexRedirect in dashboard routes", () => {
    for (const name of [
      "DatasetCompare",
      "DatasetReview",
      "TaskCompare",
      "Leaderboards",
      "ExperimentMatrix",
      "ExperimentPaths",
    ]) {
      expect(dashboardSrc).toContain(
        `import("src/pages/dashboard/Develop/${name}")`,
      );
      expect(dashboardSrc).toContain(`<${name} />`);
    }
    expect(dashboardSrc).toContain('import("./NativeCompareIndexRedirect")');
    expect(dashboardSrc).toContain("<DatasetTabGate>");
  });

  it.each([
    ["/dashboard/develop/ds-1/compare", [":dataset/compare", undefined]],
    ["/dashboard/develop/ds-1/compare/data", [":dataset/compare", "data"]],
    ["/dashboard/develop/ds-1/compare/matrix", [":dataset/compare", "matrix"]],
    ["/dashboard/develop/ds-1/compare/paths", [":dataset/compare", "paths"]],
    [
      "/dashboard/develop/ds-1/compare/summary",
      [":dataset/compare", "summary"],
    ],
    ["/dashboard/develop/ds-1/review/q-9", [":dataset/review/:queueId"]],
    [
      "/dashboard/develop/experiment/exp-1/matrix",
      ["experiment/:experimentId", "matrix"],
    ],
    [
      "/dashboard/develop/experiment/exp-1/paths",
      ["experiment/:experimentId", "paths"],
    ],
  ])("matches %s ahead of the dataset wildcard", (url, expectedTail) => {
    const matches = matchRoutes(dashboardRoutes(null, null, {}), url);
    expect(matches).not.toBeNull();
    const paths = matches.map((m) => m.route.path);
    expect(paths.slice(-expectedTail.length)).toEqual(expectedTail);
  });
});
