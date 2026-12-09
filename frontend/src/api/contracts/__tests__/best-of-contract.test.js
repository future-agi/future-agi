import { describe, expect, it } from "vitest";
import { DatasetBestOfReadResponse } from "src/generated/api-contracts/api.zod";
import { normalizeExperimentEntrySchema } from "../../../../scripts/experiment-entry-contract.mjs";
import {
  findOpenApiEndpoint,
  validateContractedRequestConfig,
  validateContractedResponse,
} from "../openapi-contract";

const dataset = "00000000-0000-4000-8000-000000000001";
const first = "00000000-0000-4000-8000-000000000002";
const second = "00000000-0000-4000-8000-000000000003";
const example = "00000000-0000-4000-8000-000000000004";
const url = `/model-hub/datasets/${dataset}/best-of/`;
const options = {
  evals: [
    {
      key: "quality",
      name: "Quality",
      output_type: "score",
      judge: false,
      judge_model: null,
    },
  ],
  rows: 1,
  outputs: 2,
  history: [],
};
const result = {
  id: "00000000-0000-4000-8000-000000000005",
  dataset_id: dataset,
  run_ids: [first, second],
  eval_key: "quality",
  eval_name: "Quality",
  output_type: "score",
  mode: "max_score",
  row_ids: null,
  status: "completed",
  judge_model: null,
  judge_calls: 0,
  judge_cost_usd: 0,
  n: 1,
  skipped: 0,
  ties: 0,
  shares: [first, second].map((run_id, index) => ({
    run_id,
    wins: 1 - index,
    ties: 0,
    share: 1 - index,
    ci: { low: 0, high: 1 },
  })),
  created_at: "2026-01-01T00:00:00Z",
  rows: [
    {
      example_id: example,
      row_order: 1,
      order: [first, second],
      scores: { [first]: 0.9, [second]: 0.1 },
      winner: first,
      tied: [],
      skipped: false,
    },
  ],
};
const envelope = (value) => ({ status: true, result: value });
const runtime = (data) => {
  const validation = validateContractedResponse({
    status: 200,
    data,
    config: { url, method: "get" },
  });
  return validation.ok && !validation.skipped;
};

it("registers the concrete response union and history filter", () => {
  const endpoint = findOpenApiEndpoint(url, "get");
  expect(endpoint?.contract.operationId).toBe("dataset_best_of_read");
  const validation = validateContractedRequestConfig({
    url,
    method: "get",
    params: { runs: `${first},${second}`, example_id: example },
  });
  expect(validation.ok).toBe(true);
  expect(validation.skipped).toBeUndefined();
  expect(
    validateContractedRequestConfig({
      url,
      method: "get",
      params: { runs: `${first},${second}`, example_id: "bad" },
    }).ok,
  ).toBe(false);
});

describe.each([
  ["runtime", runtime],
  ["generated", (data) => DatasetBestOfReadResponse.safeParse(data).success],
])("Best-of %s response union", (_name, accepts) => {
  it("accepts both concrete branches and typed nested history", () => {
    const { rows: _rows, ...summary } = result;
    expect(accepts(envelope(options))).toBe(true);
    expect(accepts(envelope(result))).toBe(true);
    expect(accepts(envelope({ ...options, history: [summary] }))).toBe(true);
    expect(accepts(envelope({ ...result, row_ids: [], rows: [], n: 0 }))).toBe(
      true,
    );
    expect(
      accepts(
        envelope({
          ...result,
          rows: [{ ...result.rows[0], winner: null, skipped: true }],
        }),
      ),
    ).toBe(true);
  });

  it.each([
    {},
    { ...options, evals: [{}] },
    { ...options, rows: [] },
    { ...options, history: [{ id: result.id }] },
    { ...result, rows: 1 },
    { ...result, rows: [{ example_id: example }] },
    { ...result, shares: [{ run_id: first, ci: {} }] },
    { ...result, run_ids: ["bad"] },
    { ...result, row_ids: "all" },
    {
      ...result,
      rows: [{ ...result.rows[0], scores: { [first]: "not numeric" } }],
    },
  ])("rejects malformed options or results %j", (value) => {
    expect(accepts(envelope(value))).toBe(false);
  });
});

it("normalizes vendor union references after Swagger conversion", () => {
  expect(
    normalizeExperimentEntrySchema({
      type: "object",
      "x-oneOf": [
        { $ref: "#/definitions/BestOfOptions" },
        { $ref: "#/definitions/BestOfResult" },
      ],
    }),
  ).toEqual({
    description: undefined,
    oneOf: [
      { $ref: "#/components/schemas/BestOfOptions" },
      { $ref: "#/components/schemas/BestOfResult" },
    ],
  });
});
