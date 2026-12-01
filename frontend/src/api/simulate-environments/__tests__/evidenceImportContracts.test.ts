import { describe, expect, it } from "vitest";
import type { ZodTypeAny } from "zod";

import {
  ModelHubDevelopsCreateDatasetFromLocalFileCreateResponse,
  ModelHubDevelopsDatasetCreationProgressReadResponse,
  ModelHubDevelopsEditDatasetBehaviorUpdateBody,
  ModelHubDevelopsEditDatasetBehaviorUpdateResponse,
  ModelHubDevelopsGetDatasetTableListResponse,
  ModelHubDevelopsGetDatasetsListResponse,
  SimulateApiHarnessEnvironmentsEvidenceImportResponse,
  SimulateApiHarnessEnvironmentsEvidenceImportReviewResponse,
  SimulateApiHarnessEnvironmentsEvidenceImportsBody,
  SimulateApiHarnessEnvironmentsEvidenceImportsDraftEvidenceCasesBody,
  SimulateApiHarnessEnvironmentsListEvidenceImportsResponse,
} from "src/generated/api-contracts/api.zod";

// Every response the Add scenarios imports read, as the backend writes it,
// parsed by the generated contract. A field the panels read that the backend
// renames, drops or makes nullable fails here before it fails in the drawer.

const ENV = "11111111-1111-4111-8111-111111111111";
const IMPORT = "22222222-2222-4222-8222-222222222222";
const DATASET = "33333333-3333-4333-8333-333333333333";
const ROW = "44444444-4444-4444-8444-444444444444";
const COLUMN = "55555555-5555-4555-8555-555555555555";
const CASE = "66666666-6666-4666-8666-666666666666";

const parse = (schema: ZodTypeAny, data: unknown) => {
  const result = schema.safeParse(data);
  // The issues name the field that drifted.
  expect(result.success ? [] : result.error.issues).toEqual([]);
  return result.success ? result.data : undefined;
};

// get-datasets, as model_hub DatasetListView writes a row: created_at is a
// minute stamp, updated_at the model's datetime.
const datasetsPage = {
  status: true,
  result: {
    datasets: [
      {
        id: DATASET,
        name: "Support evals",
        number_of_datapoints: 12,
        number_of_experiments: 0,
        number_of_optimisations: 0,
        derived_datasets: 0,
        created_at: "2026-11-30 09:12",
        dataset_type: "GenerativeLLM",
        source: "build",
        is_production: false,
        updated_at: "2026-11-30T09:12:44.120000Z",
      },
    ],
    total_pages: 1,
    total_count: 1,
  },
};

// get-dataset-table: each row holds one cell per column id.
const tablePage = {
  status: true,
  result: {
    metadata: {
      dataset_name: "Support evals",
      total_rows: 12,
      total_pages: 1,
      page_size: 30,
      current_page_index: 0,
      has_more: false,
      next_page_index: null,
      next_cursor: null,
    },
    column_config: [
      {
        id: COLUMN,
        name: "message",
        data_type: "text",
        is_visible: true,
        is_frozen: false,
        source_type: "OTHERS",
        origin_type: "OTHERS",
        source_id: COLUMN,
        order_index: 0,
        status: "Completed",
        average_score: 0,
        reason_column: false,
        is_numeric_eval: false,
        is_numeric_eval_percentage: false,
        eval_tag: [],
        metadata: {},
        choices_map: {},
      },
    ],
    table: [
      {
        row_id: ROW,
        [COLUMN]: { cell_value: "I was charged twice", status: "Completed" },
      },
    ],
    dataset_config: {},
    synthetic_dataset: false,
    is_processing_data: false,
  },
};

const uploadStarted = {
  status: true,
  result: {
    message: "Dataset creation started",
    dataset_id: DATASET,
    dataset_name: "refund-calls",
    dataset_model_type: "GenerativeLLM",
    processing_status: "queued",
    estimated_rows: 12,
    estimated_columns: 3,
  },
};

const uploadProgress = {
  status: true,
  result: {
    dataset_id: DATASET,
    dataset_name: "refund-calls",
    processing_status: "failed",
    is_processing: false,
    is_completed: false,
    is_failed: true,
    original_filename: "refund-calls.csv",
    error_message: "The file has no rows.",
  },
};

const part = (status = "missing") => ({ status, reason: "" });

// The create reply: a dataset import, its first case read and redacted.
const created = {
  id: IMPORT,
  environment_id: ENV,
  project_id: null,
  dataset_id: DATASET,
  agent_version_id: null,
  source_kind: "dataset",
  created_at: "2026-11-30T09:13:02.551000Z",
  simulated: false,
  production: false,
  drafting: false,
  cases: [
    {
      id: CASE,
      source_id: ROW,
      name: "Row 1 · Support evals",
      status: "pending",
      reason: "",
      source_available: true,
      scenario_key: "",
      scenario_name: "",
      new_checks: [],
      changed_since_import: null,
      also_from: 0,
      duplicate_of: null,
      trace_ids: [],
      started_at: null,
      ended_at: null,
      transcript: {
        ...part("present"),
        turns: [
          {
            role: "user",
            text: "I was charged twice",
            truncated: false,
            trace_id: "",
            at: null,
          },
        ],
      },
      tool_calls: { ...part(), calls: [] },
      tool_inputs: part(),
      tool_outputs: part(),
      starting_state: part(),
      labels: { ...part(), labels: [] },
      expected_outcome: { ...part(), text: "" },
    },
  ],
  redaction: { method: "presidio", reason: "", findings: [], total: 0 },
};

// The draft reply (202) is the light review, right after drafting starts.
const drafting = {
  id: IMPORT,
  source_kind: "dataset",
  source_name: "Support evals",
  project_id: null,
  dataset_id: DATASET,
  created_at: "2026-11-30T09:13:02.551000Z",
  production: false,
  simulated: false,
  drafting: true,
  goal: "reproduce",
  starting_data: "synthetic",
  suite: "Refund regressions",
  tags: ["refunds"],
  progress: {
    total: 1,
    pending: 0,
    queued: 0,
    drafting: 1,
    drafted: 0,
    blocked: 0,
    rejected: 0,
    merged: 0,
    added: 0,
    batch_size: 20,
    batches_done: 0,
    batches_total: 1,
    stopped: false,
    stopped_reason: null,
    stopped_message: "",
  },
  epoch_blocker: null,
  epoch_defaults: {
    surfaces: [{ id: "prompt", label: "Prompt", allowed: true, reason: null }],
    budget_credits: 50,
    budget_credits_max: 500,
    max_minutes_max: 120,
    reply_latency_margin_pct: 20,
    cost_margin_pct: 20,
  },
  epoch: null,
  cases: [
    {
      id: CASE,
      source_id: ROW,
      source_ref: "",
      name: "Support evals",
      status: "queued",
      reason_code: "",
      reason: "",
      scenario_name: "",
      shows: "",
      variant: 0,
      variant_of: null,
      merged_into: null,
      sources: [{ case_id: CASE, source_id: ROW, source_ref: "" }],
    },
  ],
};

// Draft imports, the environment's unfinished imports.
const listed = [
  {
    id: IMPORT,
    source_kind: "dataset",
    source_name: "Support evals",
    source_available: true,
    case_count: 1,
    added_count: 0,
    drafted_count: 0,
    queued_count: 1,
    status: "drafting",
    created_at: "2026-11-30T09:13:02.551000Z",
    can_discard: false,
  },
];

describe("the dataset panel's reads match the contract", () => {
  it("get-datasets: a dataset card's name, rows, source, tag and update", () => {
    const page = parse(ModelHubDevelopsGetDatasetsListResponse, datasetsPage);
    const [one] = page.result.datasets;
    expect(one).toMatchObject({
      name: "Support evals",
      number_of_datapoints: 12,
      source: "build",
      is_production: false,
    });
    expect(one.updated_at).toBeTruthy();
  });

  it("get-dataset-table: the columns, the rows and the counts the picker pages by", () => {
    const page = parse(ModelHubDevelopsGetDatasetTableListResponse, tablePage);
    expect(page.result.column_config[0]).toMatchObject({
      id: COLUMN,
      name: "message",
      data_type: "text",
    });
    expect(page.result.table[0].row_id).toBe(ROW);
    expect(page.result.metadata).toMatchObject({
      dataset_name: "Support evals",
      total_rows: 12,
      has_more: false,
    });
  });

  it("the production tag: the body Draft settings sends, and its reply", () => {
    parse(ModelHubDevelopsEditDatasetBehaviorUpdateBody, {
      is_production: true,
    });
    parse(ModelHubDevelopsEditDatasetBehaviorUpdateResponse, {
      status: true,
      result: "Dataset behavior updated successfully",
    });
  });
});

describe("the upload panel's file reads match the contract", () => {
  it("the new dataset's id and name, and its progress until it fails or ends", () => {
    const started = parse(
      ModelHubDevelopsCreateDatasetFromLocalFileCreateResponse,
      uploadStarted,
    );
    expect(started.result.dataset_id).toBe(DATASET);
    const progress = parse(
      ModelHubDevelopsDatasetCreationProgressReadResponse,
      uploadProgress,
    );
    expect(progress.result).toMatchObject({
      is_processing: false,
      is_completed: false,
      is_failed: true,
      error_message: "The file has no rows.",
    });
  });
});

describe("Draft settings' create and draft match the contract", () => {
  it("the create body a dataset import sends", () => {
    parse(SimulateApiHarnessEnvironmentsEvidenceImportsBody, {
      source_kind: "dataset",
      dataset_id: DATASET,
      ids: [ROW],
      selected_all_rows: false,
      columns: { roles: { [COLUMN]: "request" } },
      starting_data: "synthetic",
      suite: "Refund regressions",
      tags: ["refunds"],
    });
  });

  it("the create reply: the import's id, which drafting starts on", () => {
    const made = parse(
      SimulateApiHarnessEnvironmentsEvidenceImportResponse,
      created,
    );
    expect(made.id).toBe(IMPORT);
  });

  it("the draft body and its reply, the light review while drafting", () => {
    parse(SimulateApiHarnessEnvironmentsEvidenceImportsDraftEvidenceCasesBody, {
      all_pending: true,
    });
    const review = parse(
      SimulateApiHarnessEnvironmentsEvidenceImportReviewResponse,
      drafting,
    );
    expect(review.drafting).toBe(true);
  });

  it("the environment's unfinished imports", () => {
    const [one] = parse(
      SimulateApiHarnessEnvironmentsListEvidenceImportsResponse,
      listed,
    );
    expect(one).toMatchObject({ status: "drafting", can_discard: false });
  });
});
