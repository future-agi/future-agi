import { afterEach, describe, expect, it, vi } from "vitest";
import axiosInstance, { endpoints } from "src/utils/axios";
import {
  checkResponseContract,
  loadOpenApiContract,
} from "src/api/contracts/openapi-contract-lazy";
import { getDefaultTaskValues } from "src/sections/common/EvalsTasks/common";
import { readEvalTaskDetail } from "src/sections/common/EvalsTasks/task_detail_read";
import { extractTaskDatasetSource } from "../datasetSourceApi";

const TASK_ID = "11111111-1111-4111-8111-111111111111";
const DATASET_ID = "0b9f1c2e-3d4a-4b5c-8d6e-7f8091a2b3c4";

// get_eval_details returns the dataset source inside `filters_applied`, and
// the response contract declares those keys. The task page needs them to
// arrive whole, without a contract warning.
const datasetTaskBody = () => ({
  status: true,
  result: {
    id: TASK_ID,
    name: "Dataset task",
    project_id: "22222222-2222-4222-8222-222222222222",
    project_name: "Project One",
    status: "completed",
    failure_reason: null,
    filters_applied: {
      project_id: "22222222-2222-4222-8222-222222222222",
      source_type: "dataset",
      dataset_id: DATASET_ID,
      dataset_name: "codex-catalog-qa",
      dataset_version_id: "33333333-3333-4333-8333-333333333333",
      row_ids: ["r1", "r2"],
      column_mapping: { input: "prompt" },
      dataset_progress: { scored_row_ids: ["r1"], total_rows: 2 },
    },
    created_at: "2026-12-24T00:00:00Z",
    evals_applied: [],
    spans_limit: null,
    sampling_rate: 100,
    sampling_policy: null,
    last_run: null,
    run_type: "historical",
    row_type: "spans",
    weekly_spend_limit_usd: null,
    run_condition: null,
    webhook_configured: false,
    webhook_condition: null,
  },
});

const readThroughInterceptors = () =>
  readEvalTaskDetail(({ signal, timeout }) =>
    axiosInstance.get(endpoints.project.getEvalTaskDetails(TASK_ID), {
      signal,
      timeout,
      adapter: async (config) => ({
        data: datasetTaskBody(),
        status: 200,
        statusText: "OK",
        headers: {},
        config,
      }),
    }),
  );

const expectDatasetTask = (result) => {
  expect(result).toEqual(datasetTaskBody().result);
  expect(extractTaskDatasetSource(result)).toEqual({
    sourceType: "dataset",
    datasetId: DATASET_ID,
    datasetName: "codex-catalog-qa",
    datasetVersionId: "33333333-3333-4333-8333-333333333333",
    rowIds: ["r1", "r2"],
    columnMapping: { input: "prompt" },
  });
  expect(getDefaultTaskValues(result, null)).toMatchObject({
    sourceType: "dataset",
    datasetId: DATASET_ID,
    datasetName: "codex-catalog-qa",
    rowIds: ["r1", "r2"],
    columnMapping: { input: "prompt" },
    filters: [],
  });
};

describe("dataset task details response", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
  });

  it.each(["development", "production"])(
    "reaches the task page whole in a %s build",
    async (mode) => {
      await loadOpenApiContract();
      vi.stubEnv("MODE", mode);
      const warn = vi.spyOn(console, "warn").mockImplementation(() => {});

      const response = await readThroughInterceptors();

      expectDatasetTask(response.data.result);
      expect(warn).not.toHaveBeenCalled();
    },
  );

  it("is not checked at all in production", () => {
    vi.stubEnv("MODE", "production");
    const response = { status: 200, data: datasetTaskBody(), config: {} };
    expect(checkResponseContract(response)).toBe(response);
  });
});
