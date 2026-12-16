import { describe, expect, it, vi } from "vitest";

import { evalRunErrorMessage, executeEvalForRow } from "../evalExecution";

vi.mock("src/utils/axios", () => {
  const post = vi.fn();
  return {
    default: { post },
    endpoints: {
      develop: {
        eval: {
          evalPlayground: "/model-hub/eval-playground/",
          executeCompositeEval: (id) =>
            `/model-hub/eval-templates/${id}/composite/execute/`,
          executeCompositeEvalAdhoc:
            "/model-hub/eval-templates/composite/execute-adhoc/",
        },
      },
    },
  };
});

import axios from "src/utils/axios";

const FALLBACK = "Failed to run evaluation. Please retry.";
const LEGACY =
  "The code executor has no CODE_EXECUTOR_API_TOKEN (or one under 32 characters), so it refuses every code eval.";
const CAUSE =
  "Code evals can't run on this install because the code sandbox isn't set up.";
const NEXT =
  "Run deploy/setup.sh to check the install, then set the same CODE_EXECUTOR_API_TOKEN, at least 32 characters, on the code-executor service and on every backend service.";

const refusalBody = {
  status: false,
  type: "invalid_request_error",
  code: "bad_request",
  detail: LEGACY,
  message: LEGACY,
  result: LEGACY,
  error: {
    type: "refusal",
    kind: "setup",
    code: "SANDBOX_NOT_READY",
    cause: CAUSE,
    next: NEXT,
    retryable: false,
  },
};

const SPAN = {
  span_id: "s1",
  trace_id: "t1",
  project_id: "project-a",
  observation_type: "SPAN",
  service_name: "service-a",
  start_time: "2026-09-01T12:00:01.123456Z",
  _version: "18446744073709551614",
};

describe("eval run message for a refusal", () => {
  it("shows the cause and the next step for an axios refusal", () => {
    const err = { response: { status: 400, data: refusalBody } };
    expect(evalRunErrorMessage(err)).toBe(`${CAUSE} ${NEXT}`);
  });

  it("shows the cause and the next step for the flattened client error", () => {
    const err = { ...refusalBody, statusCode: 400 };
    const message = evalRunErrorMessage(err, FALLBACK);
    expect(message).toBe(`${CAUSE} ${NEXT}`);
    expect(message).not.toContain(FALLBACK);
  });

  it("keeps the old text for an error that is not a refusal", () => {
    expect(evalRunErrorMessage({ message: "network down" }, FALLBACK)).toBe(
      FALLBACK,
    );
    expect(evalRunErrorMessage({ message: "network down" })).toBe(FALLBACK);
  });

  it("keeps the old text when only the message says refused", () => {
    const err = {
      message: "The provider refused the request.",
      error: "refused",
    };
    expect(evalRunErrorMessage(err, FALLBACK)).toBe(FALLBACK);
  });

  it("a rejected eval run reports the refusal instead of the old text", async () => {
    axios.post.mockRejectedValueOnce({
      response: { status: 400, data: refusalBody },
    });
    const result = await executeEvalForRow({
      evalItem: { template_id: "tpl-1" },
      rowType: "Span",
      currentRow: { ...SPAN },
      spanDetail: { ...SPAN },
      mapping: {},
    });
    expect(result.ok).toBe(false);
    expect(result.errorMessage).toBe(`${CAUSE} ${NEXT}`);
  });
});
