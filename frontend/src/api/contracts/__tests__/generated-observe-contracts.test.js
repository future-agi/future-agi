import { describe, expect, it } from "vitest";

import {
  ModelHubAnnotationQueuesItemsAddItemsResponse,
  TracerObservationSpanListSpansObserveResponse,
  TracerObservationSpanListSpansResponse,
  TracerTraceAgentGraphResponse,
  TracerTraceListTracesOfSessionResponse,
  TracerTraceListTracesResponse,
  TracerTraceListVoiceCallsResponse,
  TracerTraceSessionListSessionsResponse,
} from "src/generated/api-contracts/api.zod";

const recursiveRow = {
  id: "trace-1",
  latency_ms: 12.5,
  successful: true,
  nullable_cell: null,
  dynamic_list: ["prod", 2, false, null, { nested: ["value"] }],
  metadata: { final_status: "Rechazado", score: 0.8 },
};

const column = {
  id: "metadata",
  name: "Metadata",
  is_visible: true,
  group_by: null,
  output_type: null,
  reverse_output: null,
  annotation_label_type: null,
  choices: [null, "Rechazado"],
  settings: { nested: [1, true, null] },
  choices_map: { Rechazado: { label: "Rejected" } },
  eval_template_id: null,
  annotators: ["reviewer-1"],
  source_field: null,
  parent_eval_id: null,
  // Non-eval columns serialize target_type as an explicit null.
  target_type: null,
};

const metadata = {
  total_rows: 1,
  total_rows_exact: null,
  total_rows_is_lower_bound: false,
  has_more: false,
  next_cursor: null,
  next_cursor_fingerprint: null,
  query_complete: true,
  query_status: "complete",
  query_error_code: null,
};

describe("generated Observe response contracts", () => {
  it.each([
    [
      "prototype traces",
      TracerTraceListTracesResponse,
      {
        status: true,
        result: { column_config: [column], metadata, table: [recursiveRow] },
      },
    ],
    [
      "Observe traces",
      TracerTraceListTracesOfSessionResponse,
      {
        status: true,
        result: { config: [column], metadata, table: [recursiveRow] },
      },
    ],
    [
      "Observe sessions",
      TracerTraceSessionListSessionsResponse,
      {
        status: true,
        result: { config: [column], metadata, table: [recursiveRow] },
      },
    ],
    [
      "prototype spans",
      TracerObservationSpanListSpansResponse,
      {
        status: true,
        result: { column_config: [column], metadata, table: [recursiveRow] },
      },
    ],
    [
      "Observe spans",
      TracerObservationSpanListSpansObserveResponse,
      {
        status: true,
        result: { config: [column], metadata, table: [recursiveRow] },
      },
    ],
  ])(
    "accepts %s rows with every recursive JSON value",
    (_name, schema, payload) => {
      const parsed = schema.safeParse(payload);
      expect(parsed).toMatchObject({ success: true });
      expect(parsed.data.result.table[0]).toEqual(recursiveRow);
    },
  );

  it.each([
    ["Observe traces", TracerTraceListTracesOfSessionResponse],
    ["Observe spans", TracerObservationSpanListSpansObserveResponse],
  ])("keeps an eval column's target_type on %s", (_name, schema) => {
    const evalColumn = { ...column, id: "eval-1", target_type: "trace" };
    const parsed = schema.parse({
      status: true,
      result: { config: [column, evalColumn], metadata, table: [] },
    });
    expect(parsed.result.config.map((c) => c.target_type)).toEqual([
      null,
      "trace",
    ]);
  });

  it("preserves dynamic session cells and explicit-null typed cells", () => {
    const sessionRow = {
      ...recursiveRow,
      session_id: null,
      session_name: null,
      project_id: null,
      start_time: null,
      end_time: null,
      created_at: null,
      duration: null,
      total_cost: null,
      total_tokens: null,
      total_traces_count: null,
      first_message: null,
      last_message: null,
      user_id: null,
      user_id_type: null,
      user_id_hash: null,
    };
    const parsed = TracerTraceSessionListSessionsResponse.parse({
      status: true,
      result: { config: [column], metadata, table: [sessionRow] },
    });

    expect(parsed.result.table[0]).toEqual(sessionRow);
  });

  it("preserves dynamic trace cells and explicit-null typed cells", () => {
    const traceRow = {
      ...recursiveRow,
      trace_id: null,
      project_id: null,
      trace_name: null,
      start_time: null,
      created_at: null,
      latency: null,
      status: null,
      node_type: null,
      model: null,
      provider: null,
      user_id: null,
      cost: null,
      total_tokens: null,
      prompt_tokens: null,
      completion_tokens: null,
      tags: ["prod", { name: "saved", color: "#abc" }, 3],
      input: null,
      output: null,
      eval_cell: { fail: 3 },
    };
    const parsed = TracerTraceListTracesOfSessionResponse.parse({
      status: true,
      result: { config: [column], metadata, table: [traceRow] },
    });

    expect(parsed.result.table[0]).toEqual(traceRow);
    // With saved tags off the list returns the stored JSON text as is.
    const textTagsRow = { ...recursiveRow, tags: '["prod"]' };
    expect(
      TracerTraceListTracesOfSessionResponse.parse({
        status: true,
        result: { config: [column], metadata, table: [textTagsRow] },
      }).result.table[0],
    ).toEqual(textTagsRow);
    expect(
      TracerTraceListTracesOfSessionResponse.safeParse({
        status: true,
        result: {
          config: [column],
          metadata,
          table: [{ ...recursiveRow, latency: { wrong: "shape" } }],
        },
      }),
    ).toMatchObject({ success: false });
  });

  it("preserves dynamic voice-call cells and explicit-null typed cells", () => {
    const voiceRow = {
      ...recursiveRow,
      id: null,
      trace_id: null,
      project_id: null,
      call_id: null,
      phone_number: null,
      customer_name: null,
      status: null,
      call_type: null,
      ended_reason: null,
      call_summary: null,
      started_at: null,
      created_at: null,
      ended_at: null,
      duration_seconds: null,
      cost_cents: null,
    };
    const parsed = TracerTraceListVoiceCallsResponse.parse({
      count: 1,
      count_is_lower_bound: false,
      total_pages: 1,
      current_page: 1,
      next: null,
      previous: null,
      results: [voiceRow],
      config: [column],
      has_more: false,
      next_cursor: null,
      next_cursor_fingerprint: null,
      query_complete: true,
      query_status: "complete",
    });

    expect(parsed.results[0]).toEqual(voiceRow);
  });

  it("rejects non-JSON dynamic row cells", () => {
    const payload = {
      status: true,
      result: {
        config: [column],
        metadata,
        table: [{ ...recursiveRow, unsupported: undefined }],
      },
    };

    for (const schema of [
      TracerTraceListTracesOfSessionResponse,
      TracerTraceSessionListSessionsResponse,
    ]) {
      expect(schema.safeParse(payload)).toMatchObject({ success: false });
    }
  });

  it("accepts both pending and complete exact agent-graph snapshots", () => {
    expect(
      TracerTraceAgentGraphResponse.safeParse({
        status: true,
        result: {
          nodes: [],
          edges: [],
          path_edges: [],
          query_complete: false,
          query_status: "pending",
          query_refreshing: true,
        },
      }),
    ).toMatchObject({ success: true });

    expect(
      TracerTraceAgentGraphResponse.safeParse({
        status: true,
        result: {
          nodes: [
            {
              id: "agent",
              name: "Agent",
              type: "agent",
              span_count: 2,
              avg_latency_ms: 15,
              total_tokens: 4,
              total_cost: 0.01,
              error_count: 0,
              trace_count: null,
            },
          ],
          edges: [
            {
              source: "agent",
              target: "tool",
              transition_count: 1,
              avg_latency_ms: 10,
              total_tokens: 0,
              total_cost: 0,
              error_count: 0,
              trace_count: null,
              is_self_loop: false,
            },
          ],
          path_edges: [],
          query_complete: true,
          query_status: "complete",
          query_sampled: false,
        },
      }),
    ).toMatchObject({ success: true });
  });

  it("rejects malformed agent graph nodes", () => {
    expect(
      TracerTraceAgentGraphResponse.safeParse({
        status: true,
        result: {
          nodes: [{ id: "agent" }],
          edges: [],
          path_edges: [],
        },
      }),
    ).toMatchObject({ success: false });
  });

  it("accepts voice-call pagination and recursive JSON results", () => {
    expect(
      TracerTraceListVoiceCallsResponse.safeParse({
        count: 1,
        count_is_lower_bound: false,
        total_pages: 1,
        current_page: 1,
        next: null,
        previous: null,
        results: [recursiveRow],
        config: [column],
        has_more: false,
        next_cursor: null,
        next_cursor_fingerprint: null,
        query_complete: true,
        query_status: "complete",
      }),
    ).toMatchObject({ success: true });
  });

  it("accepts terminal queue continuation metadata with explicit nulls", () => {
    expect(
      ModelHubAnnotationQueuesItemsAddItemsResponse.safeParse({
        status: true,
        result: {
          added: 1,
          duplicates: 0,
          errors: [],
          queue_status: "active",
          has_more: false,
          next_cursor: null,
          next_cursor_fingerprint: null,
        },
      }),
    ).toMatchObject({ success: true });
  });
});


it("retains the generated optional cost coverage through the nullable graph adapter", async () => {
  const { parseTraceGraphResponse } = await import("src/api/project/observe-contracts");
  const cost_coverage = { status: "partial", known_subtotal: 1.25, known_fact_count: 1, unknown_fact_count: 1 };
  const result = parseTraceGraphResponse({ status: true, result: {
    metric_name: "cost", data: [{ timestamp: "2026-10-20T12:00:00Z", value: 0.625, primary_traffic: 2, cost_coverage }],
  } });
  expect(result.data[0]).toEqual({ timestamp: "2026-10-20T12:00:00Z", value: 0.625, primary_traffic: 2, cost_coverage });
  expect(() => parseTraceGraphResponse({ status: true, result: {
    metric_name: "cost", data: [{ timestamp: "2026-10-20T12:00:00Z", value: null, cost_coverage: { ...cost_coverage, known_subtotal: "1.25" } }],
  } })).toThrow();
});
