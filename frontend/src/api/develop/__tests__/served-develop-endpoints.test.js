import { beforeEach, describe, expect, it, vi } from "vitest";
import axios, { endpoints } from "src/utils/axios";
import { hasAlignmentRoutes } from "src/sections/evals/alignment/alignmentApi";
import { resumeRuns } from "../experiment-run-actions";

describe("served Develop V2 & Evals endpoint wiring in axios.js", () => {
  const datasetId = "11111111-1111-4111-8111-111111111111";
  const experimentId = "22222222-2222-4222-8222-222222222222";
  const runId = "33333333-3333-4333-8333-333333333333";
  const viewId = "44444444-4444-4444-8444-444444444444";
  const templateId = "55555555-5555-4555-8555-555555555555";

  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("exposes all 14 served, Swagger-contracted Develop & Evals route builders", () => {
    expect(endpoints.develop.decisionModels).toBe("/agentcc/decisions/models/");
    expect(endpoints.develop.datasetRuns.run(runId)).toBe(
      `/model-hub/experiment-runs/${runId}/`,
    );
    expect(endpoints.develop.w5.addExpressionColumn(datasetId)).toBe(
      `/model-hub/develops/${datasetId}/add_expression_column/`,
    );
    expect(endpoints.develop.experiment.carryOverPreview()).toBe(
      "/model-hub/experiments/v2/carry-over-preview/",
    );
    expect(endpoints.develop.datasetRuns.resume(experimentId)).toBe(
      `/model-hub/experiments/v2/${experimentId}/resume/`,
    );
    expect(endpoints.develop.datasetRuns.resultReviews(datasetId)).toBe(
      `/model-hub/datasets/${datasetId}/result-reviews/`,
    );
    expect(endpoints.develop.r2.iterate(experimentId)).toBe(
      `/model-hub/experiments/v2/${experimentId}/runs/`,
    );
    expect(endpoints.develop.r2.quickTests(datasetId)).toBe(
      `/model-hub/datasets/${datasetId}/quick-tests/`,
    );
    expect(endpoints.develop.r2.codeSession(experimentId, runId)).toBe(
      `/model-hub/experiments/v2/${experimentId}/runs/${runId}/session/`,
    );
    expect(endpoints.develop.r3.savedViews).toBe("/model-hub/r3/saved-views/");
    expect(endpoints.develop.r3.savedView(viewId)).toBe(
      `/model-hub/r3/saved-views/${viewId}/`,
    );
    expect(endpoints.develop.kh.recordRun(experimentId, runId)).toBe(
      `/model-hub/experiments/v2/${experimentId}/runs/${runId}/record/`,
    );
    expect(endpoints.develop.w7.agreement(templateId)).toBe(
      `/model-hub/eval-templates/${templateId}/agreement/`,
    );
    expect(endpoints.develop.w7.improve(templateId)).toBe(
      `/model-hub/eval-templates/${templateId}/improve/`,
    );
    expect(hasAlignmentRoutes()).toBe(true);
  });

  it("calls resumeRuns via the wired datasetRuns.resume route", async () => {
    const postSpy = vi
      .spyOn(axios, "post")
      .mockResolvedValue({ data: { status: true } });

    await resumeRuns(experimentId, [runId]);
    expect(postSpy).toHaveBeenCalledWith(
      `/model-hub/experiments/v2/${experimentId}/resume/`,
      { run_ids: [runId] },
    );
  });
});
