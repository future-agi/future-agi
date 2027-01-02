import { afterEach, describe, expect, it, vi } from "vitest";

import {
  assertContractedResponse,
  findOpenApiEndpoint,
  shouldEnforceApiResponseContracts,
  validateContractedRequestConfig,
  validateContractedResponse,
} from "../openapi-contract";
import { OPENAPI_CONTRACT } from "../openapi-contract.generated";

describe("OpenAPI runtime contract", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("keeps the metrics rollout capability typed and default-OFF", () => {
    expect(
      OPENAPI_CONTRACT.definitions.CapabilitiesResponse.properties
        .metrics_enabled,
    ).toMatchObject({ type: "boolean", default: false });
  });

  it("keeps the voice provider import capability typed and default-OFF", () => {
    expect(
      OPENAPI_CONTRACT.definitions.CapabilitiesResponse.properties
        .voice_provider_import_enabled,
    ).toMatchObject({ type: "boolean", default: false });
  });

  it("does not expose the retired comparison route while keeping saved-run reads", () => {
    const runId = "0050b1f4-0b65-4787-bd3f-f4ad4b61e661";
    expect(
      findOpenApiEndpoint(
        `/tracer/derived-metric-runs/${runId}/compare/`,
        "get",
      ),
    ).toBeNull();
    expect(
      findOpenApiEndpoint(`/tracer/derived-metric-runs/${runId}/`, "get"),
    ).toMatchObject({
      template: "/tracer/derived-metric-runs/{id}/",
      method: "get",
    });
  });

  it("accepts a run seed as the decimal text a run shows, past what a JSON number keeps", () => {
    const run = (seed) =>
      validateContractedRequestConfig({
        url: "/simulate/api/harness-environments/0050b1f4-0b65-4787-bd3f-f4ad4b61e661/run/",
        method: "post",
        data: { scenario_ids: ["refund"], trials: 1, seed },
      });
    expect(run("42")).toMatchObject({ ok: true });
    expect(run("7902065059689103066")).toMatchObject({ ok: true });
    // Past 2^63 - 1 it is still sent: the server refuses it with its own message, never a silent client gate.
    expect(run("12345678901234567890123")).toMatchObject({ ok: true });
  });

  it("accepts the grid filters when all rows go into an existing dataset", () => {
    const uuid = "0050b1f4-0b65-4787-bd3f-f4ad4b61e661";
    expect(
      validateContractedRequestConfig({
        url: "/tracer/dataset/add_to_existing_dataset/",
        method: "post",
        data: {
          dataset_id: uuid,
          select_all: true,
          project: uuid,
          filters: [
            {
              column_id: "created_at",
              filter_config: { filter_type: "datetime" },
            },
            { column_id: "status", filter_config: null },
          ],
        },
      }),
    ).toMatchObject({ ok: true });
  });

  it("sends an actor check whatever id was typed, so the check itself says what is wrong with it", () => {
    expect(
      validateContractedRequestConfig({
        url: "/simulate/api/harness-environments/0050b1f4-0b65-4787-bd3f-f4ad4b61e661/actor-validation/",
        method: "post",
        data: {
          op: "create",
          changes: { name: "Priya Raman" },
          id: "a".repeat(70),
        },
      }),
    ).toMatchObject({ ok: true });
    // A value over a field's bound reaches the check too, which says so on that field.
    expect(
      validateContractedRequestConfig({
        url: "/simulate/api/harness-environments/0050b1f4-0b65-4787-bd3f-f4ad4b61e661/actor-validation/",
        method: "post",
        data: {
          op: "create",
          changes: { name: "x".repeat(501), max_turns: 0 },
        },
      }),
    ).toMatchObject({ ok: true });
  });

  it("accepts typed Error Feed thresholds in create, update and list contracts", () => {
    const alertId = "0050b1f4-0b65-4787-bd3f-f4ad4b61e661";
    expect(
      validateContractedRequestConfig({
        url: "/tracer/alerts/",
        method: "post",
        data: {
          kind: "error_feed",
          trigger_type: "severity_reached",
          severity_threshold: "high",
        },
      }),
    ).toMatchObject({ ok: true });
    expect(
      validateContractedRequestConfig({
        url: `/tracer/alerts/error_feed/${alertId}/`,
        method: "patch",
        data: { trigger_type: "occurrences_crossed", occurrence_threshold: 7 },
      }),
    ).toMatchObject({ ok: true });
    expect(
      validateContractedRequestConfig({
        url: "/tracer/alerts/",
        method: "post",
        data: { kind: "error_feed", occurrence_threshold: "7" },
      }).ok,
    ).toBe(false);
    expect(
      validateContractedResponse({
        config: { url: "/tracer/alerts/?kind=error_feed", method: "get" },
        status: 200,
        data: {
          status: true,
          result: {
            alerts: [
              {
                id: alertId,
                kind: "error_feed",
                name: "Occurrence alert",
                enabled: true,
                project_id: null,
                trigger_type: "occurrences_crossed",
                occurrence_threshold: 7,
                last_triggered_at: null,
                failure_reason: null,
              },
            ],
          },
        },
      }),
    ).toMatchObject({ ok: true });
  });

  it("accepts an Observe eval log's 16-hex collector span id (TH-4804)", () => {
    const traceId = "22222222-2222-4222-8222-222222222222";
    const spanId = "f9da550bd36da78b";
    const response = (sourceNavigation) => ({
      config: { url: "/model-hub/get-eval-logs", method: "get" },
      status: 200,
      data: {
        status: true,
        result: {
          log_id: "10000000-0000-4000-8000-000000000001",
          created_at: "2026-11-11T22:40:00Z",
          evaluation_id: "10000000-0000-4000-8000-000000000001",
          source: "Tracer",
          required_keys: ["output"],
          values: { output: "stored input" },
          output: { output: 1, reason: "judged the span" },
          input_data_types: { output: "text" },
          span_id: spanId,
          trace_id: traceId,
          ...sourceNavigation,
        },
      },
    });

    expect(validateContractedResponse(response())).toMatchObject({
      ok: true,
    });
    expect(
      validateContractedResponse(
        response({
          source_navigation: {
            status: "ready",
            kind: "trace",
            project_id: "33333333-3333-4333-8333-333333333333",
            trace_id: traceId,
            span_id: spanId,
            retryable: false,
          },
        }),
      ),
    ).toMatchObject({ ok: true });
  });

  it("keeps response contracts warn-only unless explicitly promoted to strict", () => {
    expect(shouldEnforceApiResponseContracts()).toBe(false);

    vi.stubEnv("VITE_API_CONTRACT_STRICT_RESPONSES", "true");
    expect(shouldEnforceApiResponseContracts()).toBe(true);

    vi.stubEnv("VITE_API_CONTRACT_STRICT_RESPONSES", "off");
    expect(shouldEnforceApiResponseContracts()).toBe(false);
  });

  it("finds endpoints across the full Management API surface", () => {
    expect(
      findOpenApiEndpoint(
        "/v1/internal/licenses/2db3e0e8-5cec-4bb3-a358-ff1ea0671599",
        "get",
      ),
    ).toMatchObject({
      template: "/v1/internal/licenses/{grant_id}",
      method: "get",
    });
    expect(
      findOpenApiEndpoint("/falcon-ai/conversations/", "post"),
    ).toMatchObject({
      template: "/falcon-ai/conversations/",
      method: "post",
    });
    expect(
      findOpenApiEndpoint("/model-hub/annotation-queues/queue-1/items/", "get"),
    ).toMatchObject({
      template: "/model-hub/annotation-queues/{queue_id}/items/",
      method: "get",
    });
  });

  it("prefers concrete routes over dynamic siblings when matching contracts", () => {
    expect(
      findOpenApiEndpoint("/model-hub/experiments/v2/list/", "get"),
    ).toMatchObject({
      template: "/model-hub/experiments/v2/list/",
      method: "get",
    });
    expect(
      findOpenApiEndpoint("/simulate/run-tests/active/", "get"),
    ).toMatchObject({
      template: "/simulate/run-tests/active/",
      method: "get",
    });
    expect(
      findOpenApiEndpoint("/tracer/feed/issues/stats/", "get"),
    ).toMatchObject({
      template: "/tracer/feed/issues/stats/",
      method: "get",
    });
  });

  it("validates request bodies from backend serializer schemas", () => {
    expect(
      validateContractedRequestConfig({
        url: "/accounts/2fa/recovery-codes/regenerate/",
        method: "post",
        data: { code: "123456", password: "password" },
      }),
    ).toMatchObject({ ok: true });

    const result = validateContractedRequestConfig({
      url: "/accounts/2fa/recovery-codes/regenerate/",
      method: "post",
      data: { code: "1", password: "" },
    });

    expect(result.ok).toBe(false);
    expect(result.error.message).toContain(
      "request body contract validation failed",
    );
  });

  it("sends a trace tag edit of more than 50 tags, which the server checks against the stored tags", () => {
    const tags = Array.from({ length: 60 }, (_, n) => ({
      name: `t${n}`,
      color: "#7857FC",
    }));
    expect(
      validateContractedRequestConfig({
        url: "/tracer/trace/0050b1f4-0b65-4787-bd3f-f4ad4b61e661/tags/",
        method: "patch",
        data: { tags },
      }),
    ).toMatchObject({ ok: true });
  });

  it("accepts an actor record of any fields on add and edit", () => {
    const base =
      "/simulate/api/harness-environments/0050b1f4-0b65-4787-bd3f-f4ad4b61e661/actors/";
    const manager = {
      id: "manager",
      name: "Priya Raman",
      role: "store manager",
      permitted_actions: ["refunds.approve"],
      constraints: { may_agree: ["Refunds up to $500"], private: [] },
      activation: {
        trigger: { kind: "on_tool", tool: "refunds.request_approval" },
        fallback: "silent",
      },
      loudness_ratio: null,
    };
    const colleague = {
      id: "colleague",
      name: "Jordan",
      channel: "audio_mix",
      loudness_ratio: 0.5,
    };
    for (const [url, method, actor] of [
      [base, "post", manager],
      [`${base}manager/`, "put", manager],
      [base, "post", colleague],
    ]) {
      expect(
        validateContractedRequestConfig({
          url,
          method,
          data: { actor, expected_revision: 0 },
        }),
      ).toMatchObject({ ok: true });
    }
  });

  it("accepts actor limits as numbers, nulls and a model name", () => {
    expect(
      validateContractedRequestConfig({
        url: "/simulate/api/harness-environments/0050b1f4-0b65-4787-bd3f-f4ad4b61e661/actor-limits/",
        method: "put",
        data: {
          limits: {
            live_turns_per_actor: 7,
            max_active: null,
            max_messages: 12,
            model: "gemini-3.7-flash",
          },
          expected_revision: 3,
        },
      }),
    ).toMatchObject({ ok: true });
  });

  it("accepts provider-ID harness requests without a source upload", () => {
    const payload = {
      schema_version: "futureagi.harness-job.v1",
      agent: {
        connector: "retell",
        mode: "connect_only",
        config: { agent_id: "agent_existing" },
        secret_refs: {
          RETELL_API_KEY: {
            manager: "platform-vault",
            key: "pending-retell_api_key",
            version: "1",
            purpose: "target_provider",
          },
        },
      },
      artifacts: { level: "full" },
      credential_values: { RETELL_API_KEY: "key_for_preflight_only" },
    };

    expect(
      validateContractedRequestConfig({
        url: "/simulate/api/harness-jobs/preflight/",
        method: "post",
        data: payload,
      }),
    ).toMatchObject({ ok: true });

    const { credential_values: _credentialValues, ...createPayload } = payload;
    expect(
      validateContractedRequestConfig({
        url: "/simulate/api/harness-jobs/",
        method: "post",
        data: createPayload,
      }),
    ).toMatchObject({ ok: true });
  });

  it("keeps generated alert-log mutation request bodies documented", () => {
    expect(
      findOpenApiEndpoint("/tracer/user-alert-logs/", "post").contract
        .requestBody,
    ).toEqual({ $ref: "#/definitions/UserAlertMonitorLogWriteRequest" });
    expect(
      findOpenApiEndpoint(
        "/tracer/user-alert-logs/7b4d69c3-6a5b-48cf-8d7e-2bcdf488e1e5/",
        "put",
      ).contract.requestBody,
    ).toEqual({ $ref: "#/definitions/UserAlertMonitorLogWriteRequest" });
    expect(
      findOpenApiEndpoint(
        "/tracer/user-alert-logs/7b4d69c3-6a5b-48cf-8d7e-2bcdf488e1e5/",
        "patch",
      ).contract.requestBody,
    ).toEqual({ $ref: "#/definitions/UserAlertMonitorLogWriteRequest" });
    expect(
      findOpenApiEndpoint("/tracer/user-alert-logs/resolve/", "post").contract
        .requestBody,
    ).toEqual({ $ref: "#/definitions/UserAlertMonitorLogResolveRequest" });
  });

  it("accepts dashboard custom time ranges without a preset sentinel", () => {
    expect(
      validateContractedRequestConfig({
        url: "/tracer/dashboard/query/",
        method: "post",
        data: {
          workflow: "observability",
          project_ids: ["5073ebad-e148-4b2b-a839-bcc51f612294"],
          time_range: {
            custom_start: "2026-05-24T14:00:00.000Z",
            custom_end: "2026-05-31T14:00:00.000Z",
          },
          granularity: "day",
          metrics: [
            {
              id: "latency",
              name: "latency",
              display_name: "Latency",
              type: "system_metric",
              source: "traces",
              aggregation: "avg",
              unit: "ms",
            },
          ],
          filters: [],
          breakdowns: [],
        },
      }),
    ).toMatchObject({ ok: true });
  });

  it("accepts JSON-valued Gateway provider config maps", () => {
    expect(
      validateContractedRequestConfig({
        url: "/agentcc/gateways/default/update-provider/",
        method: "post",
        data: {
          name: "bedrock",
          config: {
            api_format: "bedrock",
            models: ["anthropic.claude-3-haiku-20240307-v1:0"],
            default_timeout: 45,
            max_concurrent: 3,
          },
        },
      }),
    ).toMatchObject({ ok: true });
  });

  it("accepts JSON-valued Gateway guardrail config maps", () => {
    expect(
      validateContractedRequestConfig({
        url: "/agentcc/gateways/default/update-guardrail/",
        method: "post",
        data: {
          name: "keyword-blocklist",
          config: {
            enabled: true,
            action: "log",
            confidence_threshold: 0.65,
            config: {
              words: ["browser_guardrail_smoke"],
            },
          },
        },
      }),
    ).toMatchObject({ ok: true });
  });

  it("validates form bodies against the same request schema", () => {
    const body = new FormData();
    body.set("code", "123456");
    body.set("password", "password");

    expect(
      validateContractedRequestConfig({
        url: "/accounts/2fa/recovery-codes/regenerate/",
        method: "post",
        data: body,
      }),
    ).toMatchObject({ ok: true });
  });

  it("accepts multipart files for read-only file fields in request schemas", () => {
    const body = new FormData();
    body.set("dataset_id", "eeacd5c1-6491-42a6-b72d-5d36ebeee72d");
    body.set("file", new Blob(["input,output\nhello,world\n"]), "rows.csv");

    expect(
      validateContractedRequestConfig({
        url: "/model-hub/develops/add_rows_from_file/",
        method: "post",
        data: body,
      }),
    ).toMatchObject({ ok: true });

    const invalidBody = new FormData();
    invalidBody.set("dataset_id", "not-a-uuid");
    invalidBody.set("file", new Blob(["input\nhello\n"]), "rows.csv");

    expect(
      validateContractedRequestConfig({
        url: "/model-hub/develops/add_rows_from_file/",
        method: "post",
        data: invalidBody,
      }).ok,
    ).toBe(false);
  });

  it("keeps form-body coercion isolated from JSON request validation", () => {
    const body = new FormData();
    body.set("require_2fa", "true");
    body.set("require_2fa_grace_period_days", "7");

    expect(
      validateContractedRequestConfig({
        url: "/accounts/organization/2fa-policy/",
        method: "put",
        data: body,
      }),
    ).toMatchObject({ ok: true });

    const result = validateContractedRequestConfig({
      url: "/accounts/organization/2fa-policy/",
      method: "put",
      data: {
        require_2fa: true,
        require_2fa_grace_period_days: "7",
      },
    });

    expect(result.ok).toBe(false);
    expect(result.error.message).toContain(
      "request body contract validation failed",
    );
  });

  it("rejects unknown query params from the generated endpoint schema", () => {
    expect(
      validateContractedRequestConfig({
        url: "/model-hub/annotation-queues/?status=active&legacyStatus=active",
        method: "get",
      }).ok,
    ).toBe(false);

    expect(
      validateContractedRequestConfig({
        url: "/model-hub/annotation-queues/",
        method: "get",
        params: { status: "active", legacyStatus: "active" },
      }).ok,
    ).toBe(false);
  });

  it("checks the privacy mode of a project update", () => {
    const update = (pii_redaction_mode) =>
      validateContractedRequestConfig({
        url: "/tracer/project/update_project_name/",
        method: "post",
        data: {
          project_id: "11111111-1111-4111-8111-111111111111",
          name: "Checkout",
          pii_redaction_enabled: true,
          pii_redaction_mode,
          pii_custom_rules: [{ name: "id", regex: "ID-1", replacement: "ID" }],
        },
      });
    expect(update("mask_pii")).toMatchObject({ ok: true });
    expect(update("anything").ok).toBe(false);
  });

  it("does not infer an empty query contract when backend has not declared one", () => {
    const result = validateContractedRequestConfig({
      url: "/v1/internal/licenses?legacy=true",
      method: "post",
      data: {
        customer_name: "Test Corp",
        license_type: "production",
        band: "team",
        expires_at: "2027-01-01T00:00:00Z",
      },
    });

    expect(result).toMatchObject({ ok: true });
  });

  it("enforces the bounded project-list query contract", () => {
    const endpoint = findOpenApiEndpoint(
      "/tracer/project/list_projects/",
      "get",
    );
    expect(endpoint.contract.runtimeRequestValidation).toBe(true);

    expect(
      validateContractedRequestConfig({
        url: "/tracer/project/list_projects/",
        method: "get",
        params: {
          project_type: "observe",
          page_number: 0,
          page_size: 25,
        },
      }),
    ).toMatchObject({ ok: true });

    for (const params of [
      { project_type: "observe", page_number: -1, page_size: 25 },
      { project_type: "observe", page_number: 0, page_size: 101 },
      { project_type: "observe", page: 1, limit: 25 },
    ]) {
      expect(
        validateContractedRequestConfig({
          url: "/tracer/project/list_projects/",
          method: "get",
          params,
        }).ok,
      ).toBe(false);
    }
  });

  it("validates list query params the way DRF query serializers receive them", () => {
    expect(
      validateContractedRequestConfig({
        url: "/accounts/organization/members/?filter_status=Active",
        method: "get",
      }),
    ).toMatchObject({ ok: true });

    expect(
      validateContractedRequestConfig({
        url: "/accounts/organization/members/?filter_status=Active&filter_status=Pending",
        method: "get",
      }),
    ).toMatchObject({ ok: true });
  });

  it("accepts annotation queue multi-select query params from the backend contract", () => {
    expect(
      validateContractedRequestConfig({
        url: "/model-hub/annotation-queues/q-1/items/",
        method: "get",
        params: {
          status: ["pending", "completed"],
          source_type: ["trace", "dataset_row"],
          page: 1,
          limit: 25,
        },
      }),
    ).toMatchObject({ ok: true });

    expect(
      validateContractedRequestConfig({
        url: "/model-hub/annotation-queues/q-1/items/",
        method: "get",
        params: {
          sourceType: ["trace"],
        },
      }).ok,
    ).toBe(false);
  });

  it("accepts Error Feed severity filter and severity sorting", () => {
    expect(
      validateContractedRequestConfig({
        url: "/tracer/feed/issues/",
        method: "get",
        params: {
          severity: "medium",
          sort_by: "severity",
          sort_dir: "desc",
          limit: 25,
          offset: 0,
        },
      }),
    ).toMatchObject({ ok: true });
  });

  it("validates query params after dropping nullish values that Axios omits", () => {
    expect(
      validateContractedRequestConfig({
        url: "/model-hub/develops/get-datasets/",
        method: "get",
        params: {
          search_text: null,
          page: 0,
          page_size: 25,
          sort: undefined,
        },
      }),
    ).toMatchObject({ ok: true });
  });

  it("validates dataset detail grid query params against canonical backend keys", () => {
    expect(
      validateContractedRequestConfig({
        url: "/model-hub/develops/eeacd5c1-6491-42a6-b72d-5d36ebeee72d/get-dataset-table/",
        method: "get",
        params: {
          current_page_index: 0,
          page_size: 100,
          filters: "[]",
          sort: '[{"column_id":"score","type":"descending"}]',
          column_config_only: true,
        },
      }),
    ).toMatchObject({ ok: true });

    expect(
      validateContractedRequestConfig({
        url: "/model-hub/develops/eeacd5c1-6491-42a6-b72d-5d36ebeee72d/get-dataset-table/",
        method: "get",
        params: {
          current_page_index: 0,
          page_size: 100,
          filters: "[]",
          sort: '[{"column_id":"score","type":"descending"}]',
          columnConfigOnly: true,
        },
      }).ok,
    ).toBe(false);
  });

  it("does not unwrap response envelopes to hide schema drift", () => {
    const response = {
      status: 200,
      config: {
        url: "/v1/internal/licenses/2db3e0e8-5cec-4bb3-a358-ff1ea0671599",
        method: "get",
      },
      data: {
        result: {
          licenses: [],
        },
      },
    };

    const result = validateContractedResponse(response);

    expect(result.ok).toBe(false);
    expect(result.error.message).toContain(
      "response contract validation failed",
    );
    expect(result.error.message).toContain("result");
  });

  it("skips an empty 204 on an endpoint that only declares a 200, in strict mode too", () => {
    vi.stubEnv("VITE_API_CONTRACT_STRICT_RESPONSES", "true");
    const config = {
      url: "/simulate/v3/call-executions/call-1/workers/",
      method: "get",
    };
    const empty = { config, status: 204, data: "" };
    expect(assertContractedResponse(empty)).toBe(empty);
    // A 204 that does carry a body is still checked, as is an empty 200.
    expect(
      validateContractedResponse({ config, status: 204, data: { workers: 1 } })
        .ok,
    ).toBe(false);
    expect(
      validateContractedResponse({ config, status: 200, data: "" }).ok,
    ).toBe(false);
  });

  it("accepts a call's worker record with text payloads and the parts it did not see", () => {
    const call = {
      seq: 2,
      type: "tool_call",
      worker_id: "r/lookup",
      tool: "get_order",
      status: "error",
      input: "order 1042",
      output: "store unavailable",
      at: "2026-10-31T11:59:57",
      attribution: "reported",
    };
    const handOff = {
      seq: 1,
      type: "delegated",
      worker_id: "r/lookup",
      task: "find order 1042",
      at: "2026-10-31T11:59:56",
      attribution: "reported",
    };
    const record = {
      workers: [],
      events: [handOff, call],
      coordinator: null,
      collected_at: "2026-10-31T12:00:00Z",
      project_id: null,
      steps: [
        {
          kind: "handoff",
          key: 1,
          parent: null,
          depth: 1,
          worker_id: "r/lookup",
          handoff: handOff,
          returned: null,
          turn: 1,
          order: 1,
          relationship: "observed",
        },
        {
          kind: "handoff",
          key: 3,
          parent: null,
          depth: 1,
          worker_id: "r/lookup",
          handoff: null,
          returned: null,
          turn: null,
          order: 1,
          relationship: "unknown",
        },
        {
          kind: "tool_call",
          key: 2,
          parent: 1,
          depth: 1,
          worker_id: "r/lookup",
          call,
          turn: 1,
          order: 2,
          relationship: "observed",
        },
      ],
      turns: [
        {
          turn: 1,
          request: null,
          response: null,
          children: [1],
          handoffs: [1],
          calls_outside: 0,
          expects_messages: true,
        },
        {
          turn: null,
          request: null,
          response: null,
          children: [3],
          handoffs: [3],
          calls_outside: 0,
          expects_messages: false,
        },
      ],
      depth: 1,
      parallel: 0,
      asynchronous: 0,
      overlap_unknown: false,
      worker_depths: {},
      counts: {
        hand_offs: 2,
        workers: 1,
        finished: 0,
        did_not_finish: 2,
        passed: 0,
        cut_off: 0,
      },
      cut_off: false,
      beyond_boundary: false,
      placements: [],
      stopped_by_user: false,
      pending: false,
      state: "recorded",
    };
    const result = validateContractedResponse({
      config: {
        url: "/simulate/v3/call-executions/call-1/workers/",
        method: "get",
      },
      status: 200,
      data: record,
    });
    expect(result.error?.message).toBeUndefined();
    expect(result.ok).toBe(true);
  });

  it("validates default error responses instead of falling back to success schemas", () => {
    const response = {
      status: 404,
      config: {
        url: "/v1/internal/licenses/2db3e0e8-5cec-4bb3-a358-ff1ea0671599/status",
        method: "post",
      },
      data: {
        status: false,
        result: "License not found",
      },
    };

    expect(validateContractedResponse(response)).toMatchObject({
      ok: true,
      endpoint: {
        template: "/v1/internal/licenses/{grant_id}/status",
        method: "post",
      },
    });
  });

  it("accepts string and structured accounts error result contracts", () => {
    const resultSchema =
      OPENAPI_CONTRACT.definitions.AccountsErrorResponse.properties.result;

    expect(resultSchema["x-string-or-object"]).toBe(true);
    expect(resultSchema.properties.error_code.type).toBe("string");

    expect(
      validateContractedResponse({
        status: 400,
        config: { url: "/accounts/2fa/recovery-codes/", method: "get" },
        data: {
          status: false,
          result: "Invalid code. Please try again.",
        },
      }),
    ).toMatchObject({ ok: true });

    expect(
      validateContractedResponse({
        status: 400,
        config: { url: "/accounts/token/", method: "post" },
        data: {
          status: false,
          code: "LOGIN_INVALID_CREDENTIALS",
          detail: "Invalid credentials",
          result: {
            error: "Invalid credentials",
            error_code: "LOGIN_INVALID_CREDENTIALS",
          },
        },
      }),
    ).toMatchObject({ ok: true });
  });

  it("accepts arbitrary JSON response fields declared by backend serializers", () => {
    expect(
      validateContractedResponse({
        status: 200,
        config: {
          url: "/tracer/project/0cc2c8c8-58ee-4369-8f79-547c71de25cb/",
          method: "get",
        },
        data: {
          status: true,
          result: {
            id: "0cc2c8c8-58ee-4369-8f79-547c71de25cb",
            model_type: "GenerativeLLM",
            name: "Observe project",
            trace_type: "observe",
            metadata: {},
            organization: "f7f5533e-44a1-438b-9e6d-6f4747f1eb16",
            workspace: "f7f5533e-44a1-438b-9e6d-6f4747f1eb16",
            created_at: "2026-05-19T00:00:00Z",
            updated_at: "2026-05-19T00:00:00Z",
            config: [],
            source: "prototype",
            session_config: [],
            tags: [],
            sampling_rate: 0.1,
          },
        },
      }),
    ).toMatchObject({ ok: true });

    expect(
      validateContractedResponse({
        status: 200,
        config: {
          url: "/tracer/project/0cc2c8c8-58ee-4369-8f79-547c71de25cb/",
          method: "get",
        },
        data: {
          status: true,
          result: {
            id: "0cc2c8c8-58ee-4369-8f79-547c71de25cb",
            model_type: "GenerativeLLM",
            name: "Observe project",
            trace_type: "observe",
            metadata: {},
            organization: "f7f5533e-44a1-438b-9e6d-6f4747f1eb16",
            workspace: "f7f5533e-44a1-438b-9e6d-6f4747f1eb16",
            created_at: "2026-05-19T00:00:00Z",
            updated_at: "2026-05-19T00:00:00Z",
            config: [],
            source: "prototype",
            session_config: [],
            tags: [],
            sampling_rate: 0.1,
            linked_agent: null,
            has_traces: null,
          },
        },
      }),
    ).toMatchObject({ ok: true });

    expect(
      validateContractedResponse({
        status: 200,
        config: {
          url: "/tracer/project/0cc2c8c8-58ee-4369-8f79-547c71de25cb/",
          method: "get",
        },
        data: {
          status: true,
          result: {
            id: "0cc2c8c8-58ee-4369-8f79-547c71de25cb",
            model_type: "GenerativeLLM",
            name: "Observe project",
            trace_type: "observe",
            metadata: {},
            organization: "f7f5533e-44a1-438b-9e6d-6f4747f1eb16",
            workspace: "f7f5533e-44a1-438b-9e6d-6f4747f1eb16",
            created_at: "2026-05-19T00:00:00Z",
            updated_at: "2026-05-19T00:00:00Z",
            config: [],
            source: "prototype",
            session_config: [],
            tags: [],
            sampling_rate: 0.1,
            linked_agent: {
              id: "1cc2c8c8-58ee-4369-8f79-547c71de25cb",
              name: "Billing Agent",
            },
            has_traces: true,
          },
        },
      }),
    ).toMatchObject({ ok: true });

    expect(
      validateContractedResponse({
        status: 200,
        config: {
          url: "/tracer/dashboard/metrics/?sources=traces",
          method: "get",
        },
        data: {
          status: true,
          result: {
            metrics: [
              {
                name: "eval-template-id",
                property_id: "eval_template:eval-template-id",
                property_kind: "eval_template",
                display_name: "Choices eval",
                category: "eval_metric",
                source: "all",
                sources: ["all"],
                output_type: "CHOICES",
                choices: ["Passed", "Failed"],
              },
            ],
          },
        },
      }),
    ).toMatchObject({ ok: true });
  });

  it("accepts traces-of-session rows with scalar, null, array, and object cells", () => {
    // Regression: DictField(child=JSONField) typed cells as objects and
    // rejected every real (scalar) cell; a strict scalar union would reject
    // the array/object cells the row builder emits for aggregated span
    // attributes and verbatim metadata values. x-json-value now maps to a
    // real recursive JsonValue, so all valid JSON cells pass.
    const tracesOfSessionResponse = (table) => ({
      status: 200,
      config: {
        url: "/tracer/trace/list_traces_of_session/?project_id=p1",
        method: "get",
      },
      data: {
        status: true,
        result: {
          metadata: { total_rows: table.length },
          table,
          config: [
            {
              id: "trace_name",
              name: "Trace Name",
              is_visible: true,
              group_by: null,
              choices: [null],
            },
          ],
        },
      },
    });

    expect(
      validateContractedResponse(
        tracesOfSessionResponse([
          {
            trace_id: "a2f1c9d0-0000-4000-8000-000000000001",
            project_id: "p1",
            trace_name: "checkout-flow",
            start_time: "2026-01-01T00:00:00",
            created_at: "2026-01-01T00:00:00Z",
            latency: 1.42,
            status: "OK",
            node_type: "agent",
            model: "gpt-4o",
            provider: "openai",
            user_id: null,
            total_tokens: 120,
            prompt_tokens: 80,
            completion_tokens: 40,
            tags: ["prod"],
            input: { prompt: "hello" },
            output: "world",
            is_error: false,
            cost: null,
            "llm.model": ["gpt-4o", "gpt-4o-mini"],
            user_context: { plan: "pro", region: "us" },
          },
          {
            trace_id: "a2f1c9d0-0000-4000-8000-000000000002",
            start_time: "2026-01-01 00:00:00.123456",
            latency: null,
            cost: null,
            tags: [],
          },
          {
            trace_id: "a2f1c9d0-0000-4000-8000-000000000003",
            tags: '["prod"]',
          },
          {
            trace_id: "a2f1c9d0-0000-4000-8000-000000000004",
            tags: ["a", { name: "b", color: "#abc" }, 1],
          },
        ]),
      ),
    ).toMatchObject({ ok: true });

    // A malformed dynamic cell (undefined is not valid JSON) and an invalid
    // typed core cell shape must both fail.
    expect(
      validateContractedResponse(
        tracesOfSessionResponse([{ dynamic_cell: undefined }]),
      ),
    ).toMatchObject({ ok: false });
    expect(
      validateContractedResponse(
        tracesOfSessionResponse([{ latency: { wrong: "shape" } }]),
      ),
    ).toMatchObject({ ok: false });
  });

  it("accepts typed voice-call list rows with dynamic columns and rejects invalid core cells", () => {
    const voiceCallListResponse = (results) => ({
      status: 200,
      config: {
        url: "/tracer/trace/list_voice_calls/?project_id=p1",
        method: "get",
      },
      data: {
        count: results.length,
        count_is_lower_bound: false,
        total_pages: 1,
        current_page: 1,
        next: null,
        previous: null,
        results,
        config: [],
        has_more: false,
        next_cursor: null,
        next_cursor_fingerprint: null,
        query_complete: true,
        query_status: "complete",
      },
    });

    expect(
      validateContractedResponse(
        voiceCallListResponse([
          {
            id: "t-1",
            trace_id: "t-1",
            project_id: "p1",
            call_id: "call-1",
            phone_number: "+15550100",
            customer_name: "+15550100",
            status: "completed",
            call_type: "inbound",
            ended_reason: "customer-ended-call",
            call_summary: null,
            started_at: "2026-01-01T00:00:00",
            created_at: "2026-01-01T00:00:00Z",
            ended_at: "2026-01-01T00:00:42Z",
            duration_seconds: 42.5,
            cost_cents: 1.25,
            observation_span: [
              {
                id: "span-1",
                observation_type: "conversation",
                parent_span_id: null,
              },
            ],
            "custom.attr": 7,
          },
        ]),
      ),
    ).toMatchObject({ ok: true });

    expect(
      validateContractedResponse(
        voiceCallListResponse([{ duration_seconds: [1] }]),
      ),
    ).toMatchObject({ ok: false });
  });

  it("accepts array span attributes and JSON scalar picker values", () => {
    const readState = {
      query_complete: true,
      query_status: "complete",
      query_window_start: "2026-01-01T00:00:00Z",
      query_window_end: "2026-01-08T00:00:00Z",
    };

    expect(
      validateContractedResponse({
        status: 200,
        config: {
          url: "/api/traces/span-attribute-keys/?project_id=p1",
          method: "get",
        },
        data: {
          result: [{ key: "json_choices", type: "array", count: 4 }],
          ...readState,
        },
      }),
    ).toMatchObject({ ok: true });

    expect(
      validateContractedResponse({
        status: 200,
        config: {
          url: "/api/traces/span-attribute-values/?project_id=p1&key=json_choices",
          method: "get",
        },
        data: {
          result: [
            { value: "Rejected", type: "array", count: 4 },
            { value: 7, type: "array", count: 3 },
            { value: false, type: "array", count: 2 },
            { value: null, type: "array", count: 1 },
          ],
          ...readState,
        },
      }),
    ).toMatchObject({ ok: true });
  });

  it("accepts either project or workspace scope for span-attribute keys", () => {
    expect(
      validateContractedRequestConfig({
        url: "/api/traces/span-attribute-keys/",
        method: "get",
        params: { workspace_scope: true, page_size: 50 },
      }),
    ).toMatchObject({ ok: true });
    expect(
      validateContractedRequestConfig({
        url: "/api/traces/span-attribute-keys/",
        method: "get",
        params: { project_id: "c4de3065-12b5-488c-a814-aa1c8e3f856f" },
      }),
    ).toMatchObject({ ok: true });

    // The workspace widening belongs only to key inventory. The detail
    // endpoint remains project-scoped and must keep its required project_id.
    expect(
      validateContractedRequestConfig({
        url: "/api/traces/span-attribute-detail/",
        method: "get",
        params: { key: "historical.attribute" },
      }),
    ).toMatchObject({ ok: false });
  });

  describe.each([
    ["/api/traces/span-attribute-detail/", "key", {}],
    ["/api/traces/span-attribute-keys/", "q", {}],
    ["/api/traces/span-attribute-values/", "key", {}],
    [
      "/tracer/observation-span/get_span_attributes_list/",
      "q",
      {
        filters: JSON.stringify({
          project_id: "c4de3065-12b5-488c-a814-aa1c8e3f856f",
        }),
      },
    ],
  ])(
    "exact attribute-key request contract %s",
    (route, field, observationParams) => {
      // Acceptance checks only: the backend enforces the exact UTF-8 byte bound.
      // Swagger query string constraints cannot express that byte-count contract.
      it.each([
        ["ascii-over-old-limit", "a".repeat(513)],
        ["unicode-4096-bytes", "😀".repeat(1024)],
        ["whitespace-only", " \t\n"],
        ["nul", "\0"],
        ["literal-plus", "a+b"],
        ["literal-percent-zero", "%00"],
        ["combined-exact-key", " 客户\t\0+%00\n "],
      ])("preserves %s in params and encoded URL", (_label, key) => {
        const scope =
          field === "q" && observationParams.filters
            ? observationParams
            : { project_id: "c4de3065-12b5-488c-a814-aa1c8e3f856f" };
        const params = { ...scope, [field]: key };
        const encodedUrl = `${route}?${new URLSearchParams(params)}`;
        expect(
          new URL(encodedUrl, "http://offline.invalid").searchParams.get(field),
        ).toBe(key);
        for (const config of [
          { url: route, method: "get", params },
          { url: encodedUrl, method: "get" },
        ]) {
          const original = JSON.stringify(config);
          const result = validateContractedRequestConfig(config);
          expect(result.skipped).not.toBe(true);
          expect(result.ok).toBe(true);
          expect(JSON.stringify(config)).toBe(original);
        }
      });
    },
  );

  it("retains attribute values search, required project, and inventory cursor limits", () => {
    const project_id = "c4de3065-12b5-488c-a814-aa1c8e3f856f";
    const valid = (url, params) =>
      validateContractedRequestConfig({ url, method: "get", params }).ok;
    const values = "/api/traces/span-attribute-values/";
    expect(
      valid(values, { project_id, key: "ordinary", q: "x".repeat(512) }),
    ).toBe(true);
    expect(
      valid(values, { project_id, key: "ordinary", q: "x".repeat(513) }),
    ).toBe(false);
    expect(valid(values, { key: "ordinary" })).toBe(false);
    for (const route of [values, "/api/traces/span-attribute-detail/"]) {
      expect(valid(route, { project_id: "not-a-uuid", key: "ordinary" })).toBe(
        false,
      );
      expect(valid(route, { project_id })).toBe(false);
    }
    const keys = "/api/traces/span-attribute-keys/";
    expect(
      valid(keys, { project_id, page_size: 50, cursor: "x".repeat(8192) }),
    ).toBe(true);
    expect(
      valid(keys, { project_id, page_size: 50, cursor: "x".repeat(8193) }),
    ).toBe(false);
    expect(valid(keys, { project_id, page_size: 51 })).toBe(false);
    expect(valid(keys, { project_id: "not-a-uuid" })).toBe(false);
    expect(
      valid("/tracer/observation-span/get_span_attributes_list/", {
        q: "ordinary",
      }),
    ).toBe(false);
  });

  it("accepts every JSON value shape in dashboard filter-picker options", () => {
    expect(
      OPENAPI_CONTRACT.definitions.DashboardFilterValueOption.properties.value[
        "x-json-value"
      ],
    ).toBe(true);

    expect(
      validateContractedResponse({
        status: 200,
        config: {
          url: "/tracer/dashboard/filter_values/?metric_name=final_status",
          method: "get",
        },
        data: {
          status: true,
          result: {
            values: [
              { value: "Rechazado", label: "Rechazado" },
              { value: 7, label: "7" },
              { value: false, label: "false" },
              { value: ["nested", 1], label: "nested array" },
              { value: { nested: true }, label: "nested object" },
            ],
          },
        },
      }),
    ).toMatchObject({ ok: true });
  });

  it("accepts queue items with null names, listed assignees, and a null source preview", () => {
    // Regression: method fields and nullable name fields carried no declared
    // type, so drf-yasg typed them all as required strings — an unassigned,
    // unreserved, unreviewed item raised 175 warnings on a single items/ page.
    const queueItemsResponse = (item) => ({
      status: 200,
      config: {
        url: "/model-hub/annotation-queues/7d1f0c4e-0000-4000-8000-000000000001/items/?page=1",
        method: "get",
      },
      data: {
        count: 1,
        next: null,
        previous: null,
        results: [item],
      },
    });

    const unassignedItem = {
      id: "1f2e3d4c-0000-4000-8000-000000000002",
      queue: "7d1f0c4e-0000-4000-8000-000000000001",
      source_type: "trace",
      source_id: "trace-1",
      status: "pending",
      workflow_status: "pending",
      workflow_status_label: "Pending Annotation",
      priority: 0,
      order: 1,
      metadata: {},
      assigned_to: null,
      assigned_to_name: null,
      assigned_users: [
        {
          id: "9a8b7c6d-0000-4000-8000-000000000003",
          name: null,
          email: null,
        },
      ],
      reserved_by: null,
      reserved_by_name: null,
      reservation_expires_at: null,
      review_status: null,
      reviewed_by: null,
      reviewed_by_name: null,
      reviewed_at: null,
      review_notes: null,
      source_preview: null,
      comment_count: 0,
      open_feedback_count: 0,
      created_at: "2026-01-01T00:00:00Z",
    };

    expect(
      validateContractedResponse(queueItemsResponse(unassignedItem)),
    ).toMatchObject({ ok: true });

    // source_preview is x-json-value, so any valid JSON shape passes.
    expect(
      validateContractedResponse(
        queueItemsResponse({
          ...unassignedItem,
          assigned_to_name: "Ada Lovelace",
          assigned_users: [
            {
              id: "9a8b7c6d-0000-4000-8000-000000000003",
              name: "Ada Lovelace",
              email: "ada@example.com",
            },
          ],
          source_preview: { input: "hello", tags: ["a", null] },
        }),
      ),
    ).toMatchObject({ ok: true });

    // The endpoint really is validated here — a count sent as a string fails,
    // so the null-tolerance above is not just an unmatched-route skip.
    expect(
      validateContractedResponse(
        queueItemsResponse({ ...unassignedItem, comment_count: "0" }),
      ),
    ).toMatchObject({ ok: false });
  });

  it("matches attachment 204 endpoints and rejects a body on their empty 204", () => {
    const project = "0050b1f4-0b65-4787-bd3f-f4ad4b61e661";
    const noContentEndpoints = [
      { url: "/tracer/v1/attachment-media-sessions", method: "post" },
      {
        url: `/tracer/v1/projects/${project}/attachments/occurrences/${project}`,
        method: "delete",
      },
      {
        url: `/tracer/v1/projects/${project}/attachments/recordings/${project}/manifest`,
        method: "put",
      },
    ];
    for (const config of noContentEndpoints) {
      // A bodyless 204 is skipped as a matched endpoint, so the result names
      // the endpoint; an unknown route would be skipped without one.
      const empty = validateContractedResponse({
        config,
        status: 204,
        data: "",
      });
      expect(empty).toMatchObject({ ok: true, skipped: true });
      expect(empty.endpoint).toBeDefined();
      // A 204 that does carry a body still breaks the empty-body contract.
      expect(
        validateContractedResponse({ config, status: 204, data: "unexpected" }),
      ).toMatchObject({ ok: false });
    }
  });
});

describe("scenario list query contract", () => {
  const list = (params) =>
    validateContractedRequestConfig({
      url: "/simulate/api/harness-jobs/0050b1f4-0b65-4787-bd3f-f4ad4b61e661/scenarios/",
      method: "get",
      params,
    });

  it("sends the filter panel's FIELD and FIELD_not filters with the page and search", () => {
    expect(
      list({
        page: 2,
        limit: 25,
        search: "refund",
        group_by: "goal",
        "coverage.task": ["cancel order"],
        "persona.accent_not": ["Scottish", "Welsh"],
        status_not: ["failed"],
      }),
    ).toMatchObject({ ok: true });
  });

  it("still refuses a key the list does not filter on", () => {
    expect(list({ "persona.shoe_size": ["9"] })).toMatchObject({ ok: false });
  });
});

describe("generated OpenAPI contract metadata stripping", () => {
  it("preserves properties literally named title and description while stripping schema doc metadata", () => {
    const createLinearIssueProperties =
      OPENAPI_CONTRACT.definitions.CreateLinearIssue.properties;
    expect(createLinearIssueProperties).toHaveProperty("title");
    expect(createLinearIssueProperties).toHaveProperty("description");
    expect(createLinearIssueProperties.title).toEqual({ type: "string" });
    expect(createLinearIssueProperties.description).toEqual({ type: "string" });

    const schemaArrayKeys = [
      "allOf",
      "anyOf",
      "oneOf",
      "x-anyOf",
      "x-oneOf",
      "x-one-of",
    ];
    const collectMetadataViolations = (schema, schemaPath, violations) => {
      if (!schema || typeof schema !== "object") return;
      if (Array.isArray(schema)) {
        schema.forEach((item, index) =>
          collectMetadataViolations(
            item,
            `${schemaPath}[${index}]`,
            violations,
          ),
        );
        return;
      }
      if ("title" in schema) violations.push(`${schemaPath}.title`);
      if ("description" in schema) violations.push(`${schemaPath}.description`);

      if (
        schema.properties &&
        typeof schema.properties === "object" &&
        !Array.isArray(schema.properties)
      ) {
        for (const [propertyName, propertySchema] of Object.entries(
          schema.properties,
        )) {
          collectMetadataViolations(
            propertySchema,
            `${schemaPath}.properties.${propertyName}`,
            violations,
          );
        }
      }
      if ("items" in schema) {
        collectMetadataViolations(
          schema.items,
          `${schemaPath}.items`,
          violations,
        );
      }
      if (
        schema.additionalProperties &&
        typeof schema.additionalProperties === "object"
      ) {
        collectMetadataViolations(
          schema.additionalProperties,
          `${schemaPath}.additionalProperties`,
          violations,
        );
      }
      for (const arrayKey of schemaArrayKeys) {
        if (Array.isArray(schema[arrayKey])) {
          schema[arrayKey].forEach((subSchema, index) =>
            collectMetadataViolations(
              subSchema,
              `${schemaPath}.${arrayKey}[${index}]`,
              violations,
            ),
          );
        }
      }
    };

    const violations = [];
    for (const [name, definition] of Object.entries(
      OPENAPI_CONTRACT.definitions,
    )) {
      collectMetadataViolations(definition, `definitions.${name}`, violations);
    }
    for (const [route, methods] of Object.entries(OPENAPI_CONTRACT.endpoints)) {
      for (const [method, operation] of Object.entries(methods)) {
        if (operation.requestBody) {
          collectMetadataViolations(
            operation.requestBody,
            `endpoints.${route}.${method}.requestBody`,
            violations,
          );
        }
        for (const [parameterName, parameter] of Object.entries(
          operation.queryParameters || {},
        )) {
          collectMetadataViolations(
            parameter.schema,
            `endpoints.${route}.${method}.queryParameters.${parameterName}.schema`,
            violations,
          );
        }
        for (const [statusCode, responseSchema] of Object.entries(
          operation.responses || {},
        )) {
          collectMetadataViolations(
            responseSchema,
            `endpoints.${route}.${method}.responses.${statusCode}`,
            violations,
          );
        }
      }
    }

    expect(violations).toEqual([]);
  });
});
