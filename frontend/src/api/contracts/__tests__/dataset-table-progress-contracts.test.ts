import { describe, expect, it } from "vitest";

import type {
  DatasetCreationProgressResultApi,
  DatasetTableColumnApi,
} from "src/generated/api-contracts/api.schemas";
import {
  ModelHubDevelopsDatasetCreationProgressReadResponse,
  ModelHubDevelopsGetDatasetTableListResponse,
} from "src/generated/api-contracts/api.zod";

const DATASET_ID = "33333333-3333-4333-8333-333333333333";
const COLUMN_ID = "55555555-5555-4555-8555-555555555555";

describe("dataset table and creation progress nullable contracts", () => {
  it("accepts null column fields returned by get-dataset-table", () => {
    const column: DatasetTableColumnApi = {
      id: COLUMN_ID,
      name: "message",
      data_type: null,
      is_visible: true,
      is_frozen: null,
      source_type: "text",
      origin_type: null,
      source_id: null,
      order_index: 0,
      status: null,
      average_score: null,
      reason_column: false,
      is_numeric_eval: false,
      is_numeric_eval_percentage: false,
      eval_tag: [],
      metadata: {},
      choices_map: {},
    };

    const parsed = ModelHubDevelopsGetDatasetTableListResponse.safeParse({
      status: true,
      result: {
        column_config: [column],
      },
    });

    expect(parsed.success ? [] : parsed.error.issues).toEqual([]);
    if (parsed.success) {
      expect(parsed.data.result.column_config[0]).toMatchObject({
        id: COLUMN_ID,
        data_type: null,
        is_frozen: null,
        origin_type: null,
        source_id: null,
        status: null,
        average_score: null,
      });
    }
  });

  it("accepts null lifecycle timestamps and error_message in dataset-creation-progress", () => {
    const queued: DatasetCreationProgressResultApi = {
      dataset_id: DATASET_ID,
      dataset_name: "refund-calls",
      processing_status: "queued",
      is_processing: true,
      is_completed: false,
      is_failed: false,
      original_filename: null,
      estimated_rows: null,
      estimated_columns: null,
      queued_at: null,
      started_at: null,
      completed_at: null,
      failed_at: null,
      error_message: null,
    };

    const parsed =
      ModelHubDevelopsDatasetCreationProgressReadResponse.safeParse({
        status: true,
        result: queued,
      });

    expect(parsed.success ? [] : parsed.error.issues).toEqual([]);
    if (parsed.success) {
      expect(parsed.data.result).toMatchObject({
        dataset_id: DATASET_ID,
        original_filename: null,
        estimated_rows: null,
        estimated_columns: null,
        queued_at: null,
        started_at: null,
        completed_at: null,
        failed_at: null,
        error_message: null,
      });
    }
  });
});
