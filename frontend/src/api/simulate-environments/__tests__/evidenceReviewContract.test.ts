import { describe, expect, it } from "vitest";

import { validateContractedResponse } from "src/api/contracts/openapi-contract";
import {
  SimulateApiHarnessEnvironmentsEvidenceImportCaseResponse as CaseDetail,
  SimulateApiHarnessEnvironmentsEvidenceImportReviewResponse as Review,
} from "src/generated/api-contracts/api.zod";

// The review of a transcript import as the backend sends it
// (simulate/selectors/evidence_review.py import_review): a transcript import has no
// project or dataset, and a case that is no variant or merged into nothing says null.
const fresh = {
  id: "0d4c7a9e-1b2f-4c3d-8e5f-6a7b8c9d0e1f",
  source_kind: "transcript",
  source_name: null,
  project_id: null,
  dataset_id: null,
  created_at: "2026-12-01T07:30:00.123456Z",
  production: false,
  simulated: false,
  drafting: false,
  goal: "variants",
  starting_data: "synthetic",
  suite: "",
  tags: [],
  progress: {
    total: 3,
    pending: 3,
    queued: 0,
    drafting: 0,
    drafted: 0,
    blocked: 0,
    rejected: 0,
    merged: 0,
    added: 0,
    batch_size: 20,
    batches_done: 0,
    batches_total: 0,
    stopped: false,
    stopped_reason: null,
    stopped_message: "",
  },
  epoch_blocker: null,
  epoch_defaults: {
    surfaces: [
      { id: "prompt", label: "Instructions", allowed: true, reason: null },
    ],
    budget_credits: 1500,
    budget_credits_max: 50000,
    max_minutes_max: 1440,
    reply_latency_margin_pct: 25,
    cost_margin_pct: 25,
  },
  epoch: null,
  cases: [0, 1, 2].map((variant) => ({
    id: `1e5d8b0f-2c3a-4d4e-9f60-7b8c9d0e1f2${variant}`,
    source_id: "chat-1",
    source_ref: "",
    name: "chat-1",
    status: "pending",
    reason_code: "",
    reason: "",
    scenario_name: "",
    shows: "failure",
    variant,
    variant_of: variant === 0 ? null : "1e5d8b0f-2c3a-4d4e-9f60-7b8c9d0e1f20",
    merged_into: null,
    sources: [
      {
        case_id: `1e5d8b0f-2c3a-4d4e-9f60-7b8c9d0e1f2${variant}`,
        source_id: "chat-1",
        source_ref: "",
      },
    ],
  })),
};

// Stopped by the person, and its Epoch ended before it started: the epoch block has no
// fix run, and nothing is left to run.
const stoppedAndEnded = {
  ...fresh,
  progress: {
    ...fresh.progress,
    stopped: true,
    stopped_reason: "user",
    stopped_message: "You stopped drafting.",
  },
  epoch_blocker: {
    code: "evidence_nothing_to_run",
    message:
      "Nothing in this import is left to run. Import more evidence, then run Epoch.",
  },
  epoch: {
    state: "ended",
    job_id: "2f6e9c1a-3d4b-4e5f-8a71-8c9d0e1f2a3b",
    baseline_run_id: null,
    baseline_run_test_id: null,
    fix_run_id: null,
    ending: {
      code: "issue_epoch_baseline_failed",
      message:
        "The scenarios could not be run on the current version. Import more evidence, then run Epoch.",
    },
  },
};

// The draft route's 202 answer is the same review, while a batch drafts.
const drafting = {
  ...fresh,
  drafting: true,
  progress: {
    ...fresh.progress,
    pending: 0,
    queued: 0,
    drafting: 3,
    batches_total: 1,
  },
  cases: fresh.cases.map((one) => ({ ...one, status: "queued" })),
};

// One drafted case as GET evidence-imports/<id>/cases/<case_id>/ answers it
// (simulate/selectors/evidence_review.py case_detail): the builder wrote a fixture and
// one actor, and no door problem; the source can no longer be compared.
const caseDetail = {
  id: "1e5d8b0f-2c3a-4d4e-9f60-7b8c9d0e1f20",
  source_id: "chat-1",
  name: "chat-1",
  status: "drafted",
  reason: "",
  simulated: false,
  source_available: true,
  scenario_key: "evidence-1e5d8b0f2c3a",
  scenario_name: "Parcel never arrived",
  new_checks: [],
  changed_since_import: null,
  also_from: 0,
  duplicate_of: null,
  trace_ids: [],
  simulated: false,
  started_at: null,
  ended_at: null,
  transcript: {
    status: "present",
    reason: "",
    turns: [
      {
        role: "user",
        text: "Where is my parcel?",
        truncated: false,
        trace_id: "",
        at: "2026-12-01T07:30:00Z",
      },
    ],
  },
  tool_calls: { status: "missing", reason: "", calls: [] },
  tool_inputs: { status: "missing", reason: "" },
  tool_outputs: { status: "missing", reason: "" },
  starting_state: { status: "missing", reason: "" },
  labels: { status: "missing", reason: "", labels: [] },
  expected_outcome: { status: "missing", reason: "", text: "" },
  source_ref: "",
  reason_code: "",
  shows: "failure",
  draft: {
    name: "Parcel never arrived",
    instruction: "Ask where the parcel is",
    tests: "",
    use_case: "",
    fixture: { orders: [{ id: 7, status: "shipped" }] },
    sub_goals: [
      {
        name: "looks_up_order",
        what: "looks up the order",
        critical: false,
        new: false,
      },
    ],
    actors: [
      {
        id: "courier",
        instruction: "Say the parcel left the depot",
        trigger: { kind: "mid_journey", turn: 2 },
      },
    ],
    door_problem: null,
  },
  notes: null,
  evidence_class: "synthetic",
  redaction_counts: [
    { entity: "emails", count: 1, replacement: "<EMAIL_ADDRESS>" },
  ],
  tools: [{ name: "lookup_order", in_world: true }],
};

describe("the generated evidence review contract", () => {
  it("takes a review with no Epoch, not stopped, of a transcript import", () => {
    const parsed = Review.safeParse(fresh);
    expect(
      parsed.success
        ? []
        : parsed.error.issues.map((issue) => issue.path.join(".")),
    ).toEqual([]);
  });

  it("takes the draft route's 202 answer, and the route declares the review", () => {
    const parsed = Review.safeParse(drafting);
    expect(
      parsed.success
        ? []
        : parsed.error.issues.map((issue) => issue.path.join(".")),
    ).toEqual([]);
    const checked = validateContractedResponse({
      config: {
        url: "/simulate/api/harness-environments/3a4b5c6d-7e8f-4a0b-9c1d-2e3f4a5b6c7d/evidence-imports/0d4c7a9e-1b2f-4c3d-8e5f-6a7b8c9d0e1f/draft/",
        method: "post",
      },
      status: 202,
      data: drafting,
    });
    // Only the branches that skip validation carry `skipped`.
    const skipped = "skipped" in checked ? checked.skipped : undefined;
    expect([checked.ok, skipped]).toEqual([true, undefined]);
  });

  it("keeps a real case detail whole: its actors, fixture, missing door problem and redaction replacement", () => {
    expect(CaseDetail.parse(caseDetail)).toEqual(caseDetail);
  });

  it("takes a stopped review whose Epoch ended", () => {
    const parsed = Review.safeParse(stoppedAndEnded);
    expect(
      parsed.success
        ? []
        : parsed.error.issues.map((issue) => issue.path.join(".")),
    ).toEqual([]);
  });
});
