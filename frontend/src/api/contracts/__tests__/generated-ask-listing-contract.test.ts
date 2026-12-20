import { describe, expect, it } from "vitest";

import {
  SimulateV3TestExecutionAskCheckResponse,
  SimulateV3TestExecutionAskEvaluationsResponse,
} from "src/generated/api-contracts/api.zod";
import type {
  AskCheckResponseApi,
  AskEvaluationsResponseApi,
} from "src/generated/api-contracts/api.schemas";

// Bodies shaped as simulate/services/run_asks.py list_run_evaluations and
// check_run_ask send them, with every field the server may send as null set to null.

// An evaluation the run did not apply (no config id) whose one input has no kind it
// starts on, and nothing that makes the listing unavailable.
const listing: AskEvaluationsResponseApi = {
  evaluations: [
    {
      name: "refund-limit",
      description: "",
      eval_config_id: null,
      inputs: [{ key: "policy", label: "policy", kind: null }],
    },
  ],
  unavailable: null,
};

// A check that refuses nothing and has no credit estimate.
const checked: AskCheckResponseApi = {
  requested: 1,
  questions: [
    {
      name: "refund-limit",
      fingerprint: "0".repeat(64),
      kinds: ["scenario"],
      ready: 1,
      unmeasured: 0,
      not_applicable: 0,
      by_kind: {
        scenario: { present: 1, not_applicable: 0, not_captured: {} },
      },
    },
  ],
  answers: 1,
  credits_estimate: null,
  priced_by_use: ["refund-limit"],
  refusal: null,
};

describe("generated ask listing and check", () => {
  it("reads a listing whose config id, input kind and refusal are null", () => {
    // The type-check holds the constants above: a definition left out of the
    // generator's nullable list types these fields as never null.
    const parsed = SimulateV3TestExecutionAskEvaluationsResponse.parse(listing);

    expect(parsed.unavailable).toBeNull();
    expect(parsed.evaluations[0].eval_config_id).toBeNull();
    expect(parsed.evaluations[0].inputs[0].kind).toBeNull();
  });

  it("reads a check whose refusal and credit estimate are null", () => {
    const parsed = SimulateV3TestExecutionAskCheckResponse.parse(checked);

    expect(parsed.refusal).toBeNull();
    expect(parsed.credits_estimate).toBeNull();
  });

  it("refuses a listing whose config id is neither an id nor null", () => {
    const wrong = {
      ...listing,
      evaluations: [{ ...listing.evaluations[0], eval_config_id: "applied" }],
    };

    expect(
      SimulateV3TestExecutionAskEvaluationsResponse.safeParse(wrong).success,
    ).toBe(false);
  });
});
