import { describe, expect, it } from "vitest";
import { apiPath } from "src/api/contracts/api-surface";
import { validateContractedResponse } from "src/api/contracts/openapi-contract";

const MONITOR_URL = apiPath("/tracer/user-alerts/{id}/", {
  id: "0d6f3c1e-7a41-4c39-9a5e-2f1b8c4d6e70",
});

const monitor = (lastEvaluationState) => ({
  id: "0d6f3c1e-7a41-4c39-9a5e-2f1b8c4d6e70",
  project: "1b9823aa-866c-400e-b60e-d99ae498d72a",
  organization: "5c2e7f90-3b1d-4a8e-9f6c-0a1b2c3d4e5f",
  name: "Errors",
  metric_type: "count_of_errors",
  threshold_operator: "greater_than",
  threshold_type: "anomaly_detection",
  last_evaluation_state: lastEvaluationState,
  last_evaluation_at: null,
});

describe("a monitor response against the API contract", () => {
  it.each(["", "normal", "anomaly", "insufficient_history"])(
    "accepts last_evaluation_state %j",
    (state) => {
      const result = validateContractedResponse({
        config: { url: MONITOR_URL, method: "get" },
        status: 200,
        data: monitor(state),
      });
      expect(result.skipped).toBeUndefined();
      expect(result.error).toBeUndefined();
      expect(result.ok).toBe(true);
    },
  );
});
