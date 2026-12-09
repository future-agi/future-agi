import { describe, expect, it } from "vitest";

import { apiPath } from "../api-surface";
import {
  findOpenApiEndpoint,
  handleApiContractValidation,
  validateContractedRequestConfig,
  validateContractedResponse,
} from "../openapi-contract";
import examples from "./fixtures/dataset-audit.json";

const URL = "/model-hub/audit/";
const scope = `dataset:${examples.saved.data.scope.id}`;
const request = (params = { scope }) => ({ url: URL, method: "get", params });
const response = (example) => ({ ...example, config: request() });
const strictly = (result) => () =>
  handleApiContractValidation(result, { strict: true });

// The Django test asserts its real empty/read-after-save/error responses against
// these same examples. Do not mock Axios, the generated contract or its guard.
describe("dataset audit generated runtime contract", () => {
  it("publishes the route and both runtime validation extensions", () => {
    expect(apiPath(URL)).toBe(URL);
    const endpoint = findOpenApiEndpoint(URL, "get");
    expect(endpoint).toMatchObject({
      template: URL,
      method: "get",
      contract: {
        operationId: "dataset_audit_list",
        runtimeRequestValidation: true,
        runtimeResponseValidation: true,
      },
    });
    expect(endpoint.contract.responses).toEqual({
      200: { $ref: "#/definitions/DatasetAuditResponse" },
      ...Object.fromEntries(
        [400, 403, 404, 409, 500].map((status) => [
          status,
          { $ref: "#/definitions/ModelHubErrorResponse" },
        ]),
      ),
    });
  });

  it.each([
    { scope },
    { scope, page_size: 1 },
    { scope, page_size: "200" },
    {
      scope,
      action: "dataset.version_saved,dataset.label_moved",
      actor: examples.saved.data.actors[0].id,
      since: "2026-01-01T00:00:00Z",
      until: "2026-12-31T00:00:00Z",
      cursor: "opaque-next-page",
      page_size: 100,
    },
  ])("validates the actual query shape %j", (params) => {
    const result = validateContractedRequestConfig(request(params));
    expect(result.skipped).toBeUndefined();
    expect(result.ok).toBe(true);
    expect(strictly(result)).not.toThrow();
  });

  it.each([
    {},
    { scope: "" },
    { scope, page_size: 0 },
    { scope, page_size: 201 },
    { scope, page_size: "bad" },
    { scope, cursor: "" },
    { scope, surprise: "x" },
    { scope, actor: "x".repeat(65) },
  ])("refuses an invalid query without skipping validation %j", (params) => {
    const result = validateContractedRequestConfig(request(params));
    expect(result.skipped).toBeUndefined();
    expect(result.ok).toBe(false);
    expect(result.error.details).toMatchObject({
      kind: "query",
      endpoint: URL,
      method: "get",
    });
    expect(strictly(result)).toThrow(/query contract validation failed/);
  });

  it.each(Object.entries(examples))(
    "accepts the backend-asserted %s response without skipping",
    (_name, example) => {
      const result = validateContractedResponse(response(example));
      expect(result.skipped).toBeUndefined();
      expect(result.ok).toBe(true);
      expect(strictly(result)).not.toThrow();
    },
  );

  it.each([
    (body) => delete body.entries,
    (body) => delete body.coverage,
    (body) => {
      body.coverage.complete = "false";
    },
    (body) => {
      body.coverage.unrecorded_actions = [42];
    },
    (body) => delete body.coverage.notice,
    (body) => {
      body.total = "1";
    },
    (body) => {
      body.next_cursor = 12;
    },
    (body) => delete body.entries[0].diff,
    (body) => {
      body.entries[0].actor = 42;
    },
    (body) => {
      body.entries[0].source = "invented";
    },
  ])("rejects a malformed audit success response", (mutate) => {
    const data = structuredClone(examples.saved.data);
    mutate(data);
    const result = validateContractedResponse(response({ status: 200, data }));
    expect(result.skipped).toBeUndefined();
    expect(result.ok).toBe(false);
    expect(strictly(result)).toThrow(/response contract validation failed/);
  });

  it.each([400, 403, 404, 409, 500])(
    "validates the declared %s error response rather than skipping it",
    (status) => {
      const result = validateContractedResponse(
        response({ status, data: { status: "false" } }),
      );
      expect(result.skipped).toBeUndefined();
      expect(result.ok).toBe(false);
      expect(strictly(result)).toThrow(/response contract validation failed/);
    },
  );
});
