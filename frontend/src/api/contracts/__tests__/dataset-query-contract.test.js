import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import { describe, expect, it } from "vitest";

import { endpoints } from "src/utils/axios";
import { API_CONTRACT_EXCEPTIONS } from "../api-contract-exceptions";
import {
  apiPath,
  getContractedApiMethods,
  isApiContractExceptionPath,
  isContractedApiPath,
  uncontractedApiPath,
} from "../api-surface";
import {
  validateContractedRequestConfig,
  validateContractedResponse,
} from "../openapi-contract";

const QUERY_PATH = "/model-hub/datasets/query/";
const fromFrontend = (path) =>
  readFileSync(resolve(process.cwd(), path), "utf8");
const fromRepo = (path) =>
  readFileSync(resolve(process.cwd(), "..", path), "utf8");

describe("datasets query endpoint contract", () => {
  it("removes datasets/query from contract exceptions and publishes GET", () => {
    expect(API_CONTRACT_EXCEPTIONS).not.toHaveProperty(QUERY_PATH);
    expect(isApiContractExceptionPath(QUERY_PATH)).toBe(false);
    expect(() => uncontractedApiPath(QUERY_PATH)).toThrow(
      "API contract exception path is not registered",
    );
    expect(isContractedApiPath(QUERY_PATH)).toBe(true);
    expect(getContractedApiMethods(QUERY_PATH)).toEqual(["get"]);
    expect(endpoints.develop.w9.datasetsQuery).toBe(apiPath(QUERY_PATH));
  });

  it("builds datasetsQuery through apiPath in the endpoint registry", () => {
    const registry = fromFrontend("src/utils/axios.js");
    expect(registry).toContain(`datasetsQuery: apiPath("${QUERY_PATH}")`);
    expect(registry).not.toContain(`uncontractedApiPath("${QUERY_PATH}")`);
  });

  it("validates query requests and responses against the OpenAPI contract", () => {
    expect(
      validateContractedRequestConfig({
        url: QUERY_PATH,
        method: "get",
        params: {
          page: 0,
          page_size: 25,
          search_text: "refund",
          filters: JSON.stringify([
            {
              column_id: "tag",
              filter_config: {
                filter_type: "categorical",
                filter_op: "in",
                filter_value: ["golden"],
              },
            },
          ]),
          group_by: "folder",
          starred_first: "false",
        },
      }),
    ).toMatchObject({ ok: true });

    expect(
      validateContractedRequestConfig({
        url: QUERY_PATH,
        method: "get",
        params: { page_size: 101 },
      }).ok,
    ).toBe(false);

    const sampleRow = {
      id: "11111111-1111-4111-8111-111111111111",
      name: "Golden refunds",
      description: "",
      tags: ["golden"],
      metadata: { tier: 2 },
      kind: "rows",
      starred: true,
      agent_ids: [],
      agents: [],
      folder: "support/returns",
      folder_id: "22222222-2222-4222-8222-222222222222",
      number_of_datapoints: 4,
      number_of_experiments: 1,
      number_of_optimisations: 0,
      derived_datasets: 0,
      created_by: "33333333-3333-4333-8333-333333333333",
      created_by_name: "Alice",
      source: "build",
      updated_at: "2026-11-11T22:40:00Z",
      created_at: "2026-11-11 22:40",
      dataset_type: "GenerativeLLM",
    };

    expect(
      validateContractedResponse({
        config: { url: QUERY_PATH, method: "get" },
        status: 200,
        data: {
          status: true,
          result: {
            datasets: [sampleRow],
            total_pages: 1,
            total_count: 1,
            groups: [
              {
                key: "support/returns",
                label: "support/returns",
                count: 1,
                below_baseline: 0,
                datasets: [sampleRow],
              },
            ],
            folders: [
              { path: "support", count: 0, total: 1 },
              { path: "support/returns", count: 1, total: 1 },
            ],
            facets: {
              tag: [{ value: "golden", label: "golden", count: 1 }],
            },
            metadata_types: { tier: "number" },
            left_out: {},
          },
        },
      }),
    ).toMatchObject({ ok: true });

    expect(
      validateContractedResponse({
        config: { url: QUERY_PATH, method: "get" },
        status: 200,
        data: {
          status: true,
          result: {
            datasets: [],
            total_pages: 0,
            total_count: 0,
            groups: null,
            folders: [],
            facets: {},
            metadata_types: {},
            left_out: {},
          },
        },
      }),
    ).toMatchObject({ ok: true });
  });

  it("routes datasets/query/ to DatasetQueryView in model_hub", () => {
    const urls = fromRepo("futureagi/model_hub/urls.py");
    expect(urls).toContain("DatasetQueryView");
    expect(urls).toMatch(
      /path\(\s*"datasets\/query\/",\s*DatasetQueryView\.as_view\(\),/,
    );
    const view = fromRepo("futureagi/model_hub/views/dataset_query.py");
    expect(view).toContain("class DatasetQueryView(APIView):");
    expect(view).toMatch(/^ {4}def get\(self, request\):$/m);
  });
});
