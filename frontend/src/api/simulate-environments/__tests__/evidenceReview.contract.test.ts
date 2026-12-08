import { describe, expect, it } from "vitest";

import { validateContractedResponse } from "src/api/contracts/openapi-contract";
import {
  SimulateApiHarnessEnvironmentsEvidenceImportCaseResponse,
  SimulateApiHarnessEnvironmentsEvidenceImportReviewResponse,
  SimulateApiHarnessEnvironmentsPeekEvidenceSourceResponse,
} from "src/generated/api-contracts/api.zod";
import {
  BASELINE_RUN,
  BASELINE_TEST,
  ENV,
  FIX_RUN,
  IMPORT,
  caseDetail,
  epochOf,
  peek,
  progressOf,
  review,
  reviewCase,
} from "src/sections/simulate/environments/evidence/__tests__/evidenceTestKit";
import {
  caseDetail as stubCaseDetail,
  draftedReview,
} from "../../../../../e2e/flows/simulate/evidence-import-drafts.payload";

// The fixtures the drafting, review and picker tests read, and the drafts
// SIM-E2E-055 serves from the browser, are the API's real shapes. Each one
// goes through the generated zod and must come back whole: zod drops a key it
// doesn't know, so a renamed or lost field fails here, as does a null the
// contract doesn't allow.

const ROUTES = `/simulate/api/harness-environments/${ENV.id}/evidence-imports/${IMPORT}`;
const CASE_ID = "44444444-4444-4444-8444-444444444442";
const SOURCE = "7a21be04-0000-4000-8000-000000000002";

const whole = (schema: { parse: (x: unknown) => unknown }, data: unknown) =>
  expect(schema.parse(data)).toEqual(data);

const contracted = (url: string, data: unknown, method = "get") => {
  const result = validateContractedResponse({
    status: 200,
    data,
    config: { method, url },
  });
  expect(result).not.toHaveProperty("skipped", true);
  expect(result.ok).toBe(true);
};

const cases = [
  reviewCase(),
  reviewCase({
    id: CASE_ID,
    source_id: SOURCE,
    status: "blocked",
    reason_code: "not_drafted",
    scenario_name: "",
    shows: "",
  }),
];

const REVIEWS = {
  "a review before any Epoch": review(cases),
  "drafting stopped by the person": review(cases, {
    progress: progressOf(cases, {
      stopped: true,
      stopped_reason: "user",
      stopped_message: "You stopped drafting.",
    }),
  }),
  "drafting stopped at the usage limit": review(cases, {
    progress: progressOf(cases, {
      stopped: true,
      stopped_reason: "usage_limit",
      stopped_message:
        "Drafting stopped: your organization has reached its usage limit.",
    }),
  }),
  "an Epoch measuring, before its run has a page": review(
    [reviewCase({ status: "added" })],
    { epoch: epochOf() },
  ),
  "an Epoch launched from its baseline": review(
    [reviewCase({ status: "added" })],
    {
      epoch: epochOf({
        state: "launched",
        baseline_run_id: BASELINE_RUN,
        baseline_run_test_id: BASELINE_TEST,
        fix_run_id: FIX_RUN,
      }),
    },
  ),
  "an Epoch that ended, with nothing left to run": review(
    [reviewCase({ status: "added" })],
    {
      epoch: epochOf({
        state: "ended",
        baseline_run_id: BASELINE_RUN,
        baseline_run_test_id: BASELINE_TEST,
        ending: {
          code: "issue_epoch_timed_out",
          message: "The epoch timed out. Import more evidence, then run Epoch.",
        },
      }),
      epoch_blocker: {
        code: "evidence_nothing_to_run",
        message:
          "Nothing in this import is left to run. Import more evidence, then run Epoch.",
      },
    },
  ),
};

describe("evidence import review fixtures match the generated contract", () => {
  it.each(Object.entries(REVIEWS))("%s", (_, data) => {
    whole(SimulateApiHarnessEnvironmentsEvidenceImportReviewResponse, data);
    contracted(`${ROUTES}/review/`, data);
  });

  it("the stop and Run Epoch answers are the review", () => {
    contracted(
      `${ROUTES}/draft/stop/`,
      REVIEWS["drafting stopped by the person"],
      "post",
    );
    contracted(
      `${ROUTES}/run-epoch/`,
      REVIEWS["an Epoch measuring, before its run has a page"],
      "post",
    );
  });

  it("one case's draft", () => {
    const data = caseDetail();
    whole(SimulateApiHarnessEnvironmentsEvidenceImportCaseResponse, data);
    contracted(`${ROUTES}/cases/${data.id}/`, data);
  });

  it("a case not drafted yet has no draft or notes", () => {
    whole(
      SimulateApiHarnessEnvironmentsEvidenceImportCaseResponse,
      caseDetail({ status: "queued", draft: null, notes: null }),
    );
  });

  it("one source's peek", () => {
    whole(SimulateApiHarnessEnvironmentsPeekEvidenceSourceResponse, peek());
  });
});

describe("SIM-E2E-055's stubbed drafts match the generated contract", () => {
  const stub = { id: CASE_ID, source_id: SOURCE };

  it("the drafted review", () => {
    whole(
      SimulateApiHarnessEnvironmentsEvidenceImportReviewResponse,
      draftedReview(IMPORT, ENV.id, [stub]),
    );
  });

  it("one case's draft", () => {
    whole(
      SimulateApiHarnessEnvironmentsEvidenceImportCaseResponse,
      stubCaseDetail(stub),
    );
  });
});
