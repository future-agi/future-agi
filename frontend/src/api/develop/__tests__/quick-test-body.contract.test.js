// Try on one row posts one body to POST datasets/{dataset_id}/quick-tests/
// (QuickTestRequestSerializer): {row_id, trials: 1, config: {kind: "prompt",
// prompt_version_id, model: {id, params}}}. The serializer is a
// StrictInputSerializer at every level (an unknown key anywhere answers 400)
// and its validate() refuses any trials but 1. The request definition is
// read from the published contract (api_contracts/openapi/swagger.json)
// and checked the way the axios contract
// layer compiles it (openapi-contract.js schemaToZod: $ref, required, enum,
// uuid, min/max, additionalProperties, x-nullable), plus that strictness.
import React from "react";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios from "src/utils/axios";
import * as r2 from "src/api/develop/r2";
import { cardRunConfig } from "src/sections/develop-detail/Experiment/tryOnOneRowModel";
import { withRunScope } from "src/sections/common/RunSettings/tryScope";

// The new route is not in the generated contract yet, so the real apiPath
// would throw; only the transport and the endpoint helpers are replaced.
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    develop: {
      r2: {
        iterate: (experimentId) =>
          `/model-hub/experiments/v2/${experimentId}/runs/`,
        quickTests: (datasetId) =>
          `/model-hub/datasets/${datasetId}/quick-tests/`,
      },
      datasetRuns: {
        list: (datasetId) => `/model-hub/datasets/${datasetId}/runs/`,
        results: (datasetId) => `/model-hub/datasets/${datasetId}/results/`,
      },
    },
  },
}));

const PATH = "/model-hub/datasets/{dataset_id}/quick-tests/";
const CONTRACT = join(
  dirname(fileURLToPath(import.meta.url)),
  "..",
  "..",
  "..",
  "..",
  "..",
  "api_contracts",
  "openapi",
  "swagger.json",
);
const SPEC = JSON.parse(readFileSync(CONTRACT, "utf8"));

const DATASET = "11111111-1111-4111-8111-111111111111";
const ROW = "55555555-5555-4555-8555-555555555555";
const VERSION = "77777777-7777-4777-8777-777777777777";
const RUN = "99999999-9999-4999-8999-999999999999";
const EXPERIMENT = "88888888-8888-4888-8888-888888888888";
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const REF = /^#\/definitions\/(.+)$/;
function resolve(schema) {
  const name = REF.exec(String(schema?.$ref ?? ""))?.[1];
  if (!name) return schema;
  const def = SPEC.definitions?.[name];
  if (!def) throw new Error(`definition ${name} is not in the contract`);
  return def;
}

/** Every reason the request body is refused (empty when accepted). */
function problemsOf(value, schemaOrRef, path = "body") {
  const schema = resolve(schemaOrRef);
  if (!schema) return [];
  if (value === null) return schema["x-nullable"] ? [] : [`${path} is null`];
  if (Array.isArray(schema.enum))
    return schema.enum.includes(value)
      ? []
      : [`${path} ${JSON.stringify(value)} is not one of ${schema.enum}`];
  // A kind-discriminated union (QuickTestConfig): the discriminator value
  // picks the one per-kind definition the serializer validates against.
  if (schema.discriminator && schema["x-discriminator-mapping"]) {
    if (!value || typeof value !== "object" || Array.isArray(value))
      return [`${path} is not an object`];
    const key = schema.discriminator;
    const mapping = schema["x-discriminator-mapping"];
    if (value[key] === undefined) return [`${path}.${key} is missing`];
    if (!mapping[value[key]])
      return [
        `${path}.${key} ${JSON.stringify(value[key])} is not one of ${Object.keys(mapping)}`,
      ];
    return problemsOf(value, { $ref: mapping[value[key]] }, path);
  }
  const type = schema.type || (schema.properties ? "object" : undefined);
  if (type === "array") {
    if (!Array.isArray(value)) return [`${path} is not an array`];
    if (Number.isInteger(schema.maxItems) && value.length > schema.maxItems)
      return [`${path} has too many items`];
    return value.flatMap((item, i) =>
      problemsOf(item, schema.items, `${path}[${i}]`),
    );
  }
  if (type === "object") {
    if (!value || typeof value !== "object" || Array.isArray(value))
      return [`${path} is not an object`];
    const props = schema.properties ?? {};
    const out = (schema.required ?? [])
      .filter((k) => value[k] === undefined)
      .map((k) => `${path}.${k} is missing`);
    Object.keys(value).forEach((k) => {
      if (value[k] === undefined) return;
      if (props[k]) out.push(...problemsOf(value[k], props[k], `${path}.${k}`));
      else if (
        schema.additionalProperties &&
        typeof schema.additionalProperties === "object"
      )
        out.push(
          ...problemsOf(value[k], schema.additionalProperties, `${path}.${k}`),
        );
      else if (
        Object.keys(props).length ||
        schema.additionalProperties === false
      )
        // StrictInputSerializer: an unknown key at any level answers 400.
        out.push(`${path}.${k} is unknown`);
    });
    return out;
  }
  if (type === "integer" || type === "number") {
    const ok =
      type === "integer" ? Number.isInteger(value) : Number.isFinite(value);
    if (!ok)
      return [`${path} is not ${type === "integer" ? "an" : "a"} ${type}`];
    if (typeof schema.minimum === "number" && value < schema.minimum)
      return [`${path} is under ${schema.minimum}`];
    if (typeof schema.maximum === "number" && value > schema.maximum)
      return [`${path} is over ${schema.maximum}`];
    return [];
  }
  if (type === "string") {
    if (typeof value !== "string") return [`${path} is not a string`];
    if (schema.format === "uuid" && !UUID.test(value))
      return [`${path} is not a uuid`];
    if (Number.isInteger(schema.minLength) && value.length < schema.minLength)
      return [`${path} is too short`];
    if (Number.isInteger(schema.maxLength) && value.length > schema.maxLength)
      return [`${path} is too long`];
    return [];
  }
  if (type === "boolean")
    return typeof value === "boolean" ? [] : [`${path} is not a boolean`];
  return [];
}

const bodyRef = () => {
  const op = SPEC.paths?.[PATH]?.post;
  const param = (op?.parameters ?? []).find((p) => p.in === "body");
  return param?.schema ?? null;
};

/** Why QuickTestRequestSerializer refuses `body` (400), or [] for none. */
function refusals(body) {
  const out = problemsOf(body, bodyRef());
  // validate(): the native runner runs one trial.
  if (Number.isInteger(body?.trials) && body.trials !== 1)
    out.push("body.trials is not 1");
  return out;
}

// A prompt card as the configure step holds it: a dotted model name, the
// editor's camelCase params, a mapping and tools the quick test does not
// take.
const CARD = {
  targetType: "prompt",
  promptId: "p1",
  name: "Support reply",
  promptVersion: VERSION,
  versionLabel: "V3",
  model: [{ value: "gpt-4.1-mini" }],
  modelParams: {
    "gpt-4__DOT__1-mini": {
      temperature: 0.2,
      maxTokens: 256,
      topP: 0.9,
    },
  },
  variableMapping: { customer_message: "c2" },
  toolSetup: {
    versionTools: [{ name: "lookup_order" }],
    mode: "per_tool",
    perTool: { lookup_order: "live" },
    endpoints: { lookup_order: "https://orders.acme.test" },
    maxToolTurns: 2,
  },
};
// What TryOnOneRow hands the hook: the card config with the Data step's
// row scope.
const SENT = withRunScope(cardRunConfig(CARD), { rowIds: [ROW] });
const EXPECTED = {
  row_id: ROW,
  trials: 1,
  config: {
    kind: "prompt",
    prompt_version_id: VERSION,
    model: {
      id: "gpt-4.1-mini",
      params: { temperature: 0.2, max_tokens: 256, top_p: 0.9 },
    },
  },
};

describe("the quick-test contract", () => {
  it("declares the request body of the quick-tests route", () => {
    expect(bodyRef()).toEqual({ $ref: "#/definitions/QuickTestRequest" });
    expect(resolve(bodyRef()).required).toEqual(
      expect.arrayContaining(["row_id", "trials", "config"]),
    );
  });

  it("refuses what the strict serializer refuses", () => {
    const plain = {
      ...EXPECTED,
      config: { ...EXPECTED.config, model: { id: "gpt-4.1-mini" } },
    };
    expect(refusals(plain)).toEqual([]);
    expect(refusals({ ...plain, dataset_id: DATASET })).toEqual([
      "body.dataset_id is unknown",
    ]);
    expect(refusals({ ...plain, trials: 2 })).toEqual(["body.trials is not 1"]);
    expect(refusals({ row_id: ROW, config: plain.config })).toEqual([
      "body.trials is missing",
    ]);
    expect(
      refusals({ ...plain, config: { ...plain.config, kind: "agent" } }),
    ).toEqual(
      expect.arrayContaining([
        "body.config.prompt_version_id is unknown",
        "body.config.agent_version is missing",
      ]),
    );
    expect(
      refusals({ ...plain, config: { ...plain.config, kind: "harness" } }),
    ).toHaveLength(1);
    expect(
      refusals({
        ...plain,
        config: { ...plain.config, model: { id: "m", provider: "x" } },
      }),
    ).toEqual(["body.config.model.provider is unknown"]);
    expect(refusals({ ...plain, config: SENT })).toEqual(
      expect.arrayContaining([
        "body.config.prompt is unknown",
        "body.config.prompt_version_id is missing",
      ]),
    );
  });

  it("accepts the numeric model params a card sends", () => {
    // temperature / max_tokens / top_p are numbers on the wire; the
    // contract layer compiles params' additionalProperties into the check.
    expect(refusals(EXPECTED)).toEqual([]);
  });
});

const GRAPH = "66666666-6666-4666-8666-666666666666";
const AGENT_VERSION = "44444444-4444-4444-8444-444444444444";
const COLUMN = "33333333-3333-4333-8333-333333333333";
const AGENT_CARD = {
  targetType: "agent",
  agentId: GRAPH,
  name: "Router",
  agentVersion: AGENT_VERSION,
  versionLabel: "3",
  variableMapping: { query: COLUMN },
};
const AGENT_EXPECTED = {
  row_id: ROW,
  trials: 1,
  config: { kind: "agent", agent_id: GRAPH, agent_version: AGENT_VERSION },
};
const HTTP_CARD = {
  targetType: "http",
  name: "Support bot",
  variableMapping: { question: COLUMN },
  http: {
    url: "https://bot.acme.test/answer",
    method: "POST",
    bodyTemplate: '{"q": "{{question}}"}',
    outputPath: "$.reply",
    headers: [{ name: "Authorization", secret: "BOT_KEY", scheme: "bearer" }],
    timeout_seconds: 10,
  },
};
const HTTP_EXPECTED = {
  row_id: ROW,
  trials: 1,
  config: {
    kind: "http",
    http: {
      url: "https://bot.acme.test/answer",
      method: "POST",
      body_template: '{"q": "{{question}}"}',
      output_path: "$.reply",
      headers: [{ name: "Authorization", secret: "BOT_KEY", scheme: "bearer" }],
      timeout_seconds: 10,
    },
    variable_mapping: { question: COLUMN },
  },
};

describe("the quick-test contract for agent and HTTP cards", () => {
  it("accepts the agent and HTTP bodies", () => {
    expect(refusals(AGENT_EXPECTED)).toEqual([]);
    expect(refusals(HTTP_EXPECTED)).toEqual([]);
  });

  it("refuses fields of another kind and unknown fields", () => {
    const agent = AGENT_EXPECTED.config;
    expect(
      refusals({ ...AGENT_EXPECTED, config: { ...agent, model: { id: "m" } } }),
    ).toEqual(["body.config.model is unknown"]);
    expect(
      refusals({
        ...AGENT_EXPECTED,
        config: { ...agent, variable_mapping: {} },
      }),
    ).toEqual(["body.config.variable_mapping is unknown"]);
    const http = HTTP_EXPECTED.config;
    expect(
      refusals({
        ...HTTP_EXPECTED,
        config: { ...http, http: { ...http.http, bodyTemplate: "x" } },
      }),
    ).toEqual(["body.config.http.bodyTemplate is unknown"]);
    expect(
      refusals({ ...HTTP_EXPECTED, config: { ...http, name: "Support bot" } }),
    ).toEqual(["body.config.name is unknown"]);
    expect(refusals({ ...HTTP_EXPECTED, config: { kind: "http" } })).toEqual([
      "body.config.http is missing",
    ]);
  });

  it("builds the agent body from the card config", () => {
    const sent = withRunScope(cardRunConfig(AGENT_CARD), { rowIds: [ROW] });
    const body = r2.quickTestBodyOf(sent, ROW);
    expect(body).toEqual(AGENT_EXPECTED);
    expect(refusals(body)).toEqual([]);
  });

  it("builds the HTTP body from the card config", () => {
    const sent = withRunScope(cardRunConfig(HTTP_CARD), { rowIds: [ROW] });
    const body = r2.quickTestBodyOf(sent, ROW);
    expect(body).toEqual(HTTP_EXPECTED);
    expect(refusals(body)).toEqual([]);
  });
});

describe("Try on one row sends exactly QuickTestRequest", () => {
  let client;
  beforeEach(() => {
    axios.post.mockReset();
    client = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
  });
  afterEach(() => client.clear());

  it("builds the body from the card config, dropping client-only keys", () => {
    expect(typeof r2.quickTestBodyOf).toBe("function");
    const body = r2.quickTestBodyOf(SENT, ROW);
    expect(body).toEqual(EXPECTED);
    expect(refusals(body)).toEqual([]);
  });

  it("sends snake_case model params even when the card holds both casings", () => {
    const config = {
      ...SENT,
      model: {
        id: "gpt-4.1-mini",
        params: {
          maxTokens: 64,
          max_tokens: 999,
          response_format: "json_object",
        },
      },
    };
    const body = r2.quickTestBodyOf(config, ROW);
    expect(body.config.model).toEqual({
      id: "gpt-4.1-mini",
      params: { max_tokens: 64, response_format: "json_object" },
    });
  });

  it("posts the body to the dataset's quick-tests route and returns the run", async () => {
    axios.post.mockResolvedValue({
      status: 202,
      data: {
        status: true,
        result: { run_id: RUN, experiment_id: EXPERIMENT },
      },
    });
    const wrapper = ({ children }) =>
      React.createElement(QueryClientProvider, { client }, children);
    const { result } = renderHook(() => r2.useTryOnOneRow(), { wrapper });
    let out;
    await act(async () => {
      out = await result.current.mutateAsync({
        datasetId: DATASET,
        rowId: ROW,
        config: SENT,
      });
    });
    expect(axios.post).toHaveBeenCalledTimes(1);
    const [url, body] = axios.post.mock.calls[0];
    expect(url).toBe(`/model-hub/datasets/${DATASET}/quick-tests/`);
    expect(body).toEqual(EXPECTED);
    expect(refusals(body)).toEqual([]);
    expect(out).toEqual({ run_id: RUN, experiment_id: EXPERIMENT });
  });
});
