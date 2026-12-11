import { readFileSync } from "node:fs";
import { join } from "node:path";
import process from "node:process";
import { describe, expect, it } from "vitest";

import { validateContractedResponse } from "src/api/contracts/openapi-contract";
import {
  SimulateAgentDefinitionsVersionsEvalSummaryListResponse,
  SimulateRunTestsEvalSummaryComparisonListResponse,
  SimulateRunTestsEvalSummaryListResponse,
} from "src/generated/api-contracts/api.zod";
import payloads from "../../../../../futureagi/simulate/tests/eval_summary_payloads.json";

// These are the real eval summary responses: the backend test
// test_eval_summary_payload_matches_its_serializer compares each endpoint's
// response with the same fixture, and writes the responses it read to
// EVAL_SUMMARY_PAYLOAD_DIR when that is set. They include a binding named null
// and one named "". Each must come back whole from the generated zod (zod drops
// a key it doesn't know) and pass the runtime contract check.
const payloadDir = process.env.EVAL_SUMMARY_PAYLOAD_DIR;

const RUN_TEST = "0b5d0b1f-8d43-4c55-9d3e-7d4c1a526a10";
const AGENT = "7a21be04-0000-4000-8000-000000000002";
const VERSION = "44444444-4444-4444-8444-444444444442";

const ENDPOINTS = {
  run_test: {
    schema: SimulateRunTestsEvalSummaryListResponse,
    url: `/simulate/run-tests/${RUN_TEST}/eval-summary/`,
  },
  comparison: {
    schema: SimulateRunTestsEvalSummaryComparisonListResponse,
    url: `/simulate/run-tests/${RUN_TEST}/eval-summary-comparison/`,
  },
  agent_version: {
    schema: SimulateAgentDefinitionsVersionsEvalSummaryListResponse,
    url: `/simulate/agent-definitions/${AGENT}/versions/${VERSION}/eval-summary/`,
  },
} as const;

type Endpoint = keyof typeof ENDPOINTS;

const payloadFor = (endpoint: Endpoint): unknown =>
  payloadDir
    ? JSON.parse(readFileSync(join(payloadDir, `${endpoint}.json`), "utf8"))
    : payloads[endpoint];

const bindingNames = (data: unknown): unknown[] => {
  const result = (data as { result: unknown }).result;
  const templates = Array.isArray(result)
    ? result
    : Object.values(result as Record<string, unknown[]>).flat();
  return (templates as { result: { name: unknown }[] }[]).flatMap((template) =>
    template.result.map((binding) => binding.name),
  );
};

describe("generated eval summary contract", () => {
  it.each(Object.keys(ENDPOINTS) as Endpoint[])(
    "accepts the real %s payload whole",
    (endpoint) => {
      const { schema, url } = ENDPOINTS[endpoint];
      const data = payloadFor(endpoint);

      expect(bindingNames(data)).toEqual(
        expect.arrayContaining([null, "", "Score", "Mood"]),
      );
      expect(schema.parse(data)).toEqual(data);

      const result = validateContractedResponse({
        status: 200,
        data,
        config: { method: "get", url },
      });
      expect(result).not.toHaveProperty("skipped", true);
      expect(result.ok).toBe(true);
    },
  );

  // A template whose bindings have nothing graded reports no total, and a
  // binding with nothing graded reports no average.
  const TOTALS = ["total_pass_rate", "total_avg", "total_choices_avg"] as const;

  const withNothingGraded = (data: unknown): unknown => {
    const copy = structuredClone(data) as { result: unknown };
    const templates = Array.isArray(copy.result)
      ? copy.result
      : Object.values(copy.result as Record<string, unknown[]>).flat();
    for (const template of templates as Record<string, unknown>[]) {
      for (const total of TOTALS) {
        if (total in template) template[total] = null;
      }
      for (const binding of template.result as Record<string, unknown>[]) {
        if ("avg_score" in binding) binding.avg_score = null;
      }
    }
    return copy;
  };

  it.each(Object.keys(ENDPOINTS) as Endpoint[])(
    "accepts a %s payload with nothing graded",
    (endpoint) => {
      const { schema, url } = ENDPOINTS[endpoint];
      const data = withNothingGraded(payloadFor(endpoint));

      expect(schema.parse(data)).toEqual(data);

      const result = validateContractedResponse({
        status: 200,
        data,
        config: { method: "get", url },
      });
      expect(result).not.toHaveProperty("skipped", true);
      expect(result.ok).toBe(true);
    },
  );
});
