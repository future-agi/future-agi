import { describe, expect, it } from "vitest";
import {
  parseAxiosResult,
  parseSpanObserveListResponse,
  parseTraceGraphResponse,
  parseTraceObserveListResponse,
  parseVoiceCallDetailResponse,
  parseVoiceCallListResponse,
} from "../observe-contracts";

const emptyObserveListBody = {
  status: true,
  result: {
    metadata: {
      total_rows: 0,
      has_more: false,
      next_cursor: null,
    },
    table: [],
    config: [],
  },
};

describe("Observe API response contracts", () => {
  it.each([true, false])("retains the project skill link probe (%s)", (exists) => {
    const result = { ...emptyObserveListBody.result, metadata: { total_rows: 0, skill_links_exist: exists } };
    expect(parseTraceObserveListResponse({ status: true, result }).metadata.skill_links_exist).toBe(exists);
  });

  it.each([
    ["stored JSON text (saved tags off)", '["a"]'],
    ["empty stored JSON text", "[]"],
    ["string tags", ["prod"]],
    ["saved {name, color} tags", ["a", { name: "b", color: "#abc" }]],
    ["ingested numbers", [1, "x"]],
    ["no tags", null],
  ])("keeps every trace row whose tags are %s", (_label, tags) => {
    const row = {
      trace_id: "t-1",
      trace_name: "checkout",
      start_time: "2026-01-01T00:00:00",
      latency: 1.5,
      cost: null,
      tags,
    };
    const result = parseTraceObserveListResponse({
      status: true,
      result: {
        ...emptyObserveListBody.result,
        metadata: { total_rows: 1 },
        table: [row],
      },
    });
    expect(result.table).toEqual([row]);
  });

  it.each([
    ["in a session", "5f1c7a52-0d5e-4c0b-9a51-3f6d1f0f7a11"],
    ["in no session", null],
  ])("keeps the row of a trace %s", (_label, trace_session_id) => {
    const row = { trace_id: "t-1", trace_name: "checkout", trace_session_id };
    const result = parseTraceObserveListResponse({
      status: true,
      result: {
        ...emptyObserveListBody.result,
        metadata: { total_rows: 1 },
        table: [row],
      },
    });
    expect(result.table).toEqual([row]);
  });

  it("parses preserved core trace cells alongside custom span attributes and rejects clobbered core types", () => {
    const validRow = {
      trace_id: "t-1",
      project_id: "p-1",
      trace_name: "checkout",
      start_time: "2026-08-15T12:00:00Z",
      created_at: "2026-08-15T12:00:00Z",
      user_id: "core-user",
      status: "SUCCESS",
      latency: 12.5,
      model: "gpt-4o",
      provider: "openai",
      cost: 0.02,
      custom_attr: "v",
    };
    const parsed = parseTraceObserveListResponse({
      status: true,
      result: {
        ...emptyObserveListBody.result,
        metadata: { total_rows: 1 },
        table: [validRow],
      },
    });
    expect(parsed.table).toEqual([validRow]);

    for (const badOverride of [
      { user_id: 12345 },
      { status: 200 },
      { latency: "1.2s" },
      { model: { name: "x" } },
      { cost: "free" },
    ]) {
      expect(() =>
        parseTraceObserveListResponse({
          status: true,
          result: {
            ...emptyObserveListBody.result,
            metadata: { total_rows: 1 },
            table: [{ ...validRow, ...badOverride }],
          },
        }),
      ).toThrow();
    }
  });

  it.each([
    ["trace", parseTraceObserveListResponse],
    ["span", parseSpanObserveListResponse],
  ])("returns only the canonical %s-list result", (_label, parse) => {
    expect(parse(emptyObserveListBody)).toEqual(emptyObserveListBody.result);
    expect(() => parse({ data: emptyObserveListBody })).toThrow();
    expect(() => parse({ result: emptyObserveListBody.result })).toThrow();
  });

  it("requires the generated graph wrapper and returns its sole result shape", () => {
    const body = {
      status: true,
      result: {
        metric_name: "latency",
        data: [],
        query_complete: true,
        query_status: "complete",
        query_sampled: false,
      },
    };

    expect(parseTraceGraphResponse(body)).toEqual(body.result);
    expect(() => parseTraceGraphResponse(body.result)).toThrow();
  });

  it("keeps the declared series statistic through the generated parser", () => {
    // Zod strips undeclared keys: this fails if the OpenAPI contract or its
    // generated parser loses metric_statistic.
    const body = {
      status: true,
      result: {
        metric_name: "latency",
        metric_statistic: "mean",
        data: [],
        query_complete: true,
        query_status: "complete",
        query_sampled: false,
      },
    };

    expect(parseTraceGraphResponse(body).metric_statistic).toBe("mean");
  });

  it("accepts a series statistic this client does not know", () => {
    // The statistic is an open vocabulary for clients: a newer server may add
    // one (for example p95) while an older tab is still open. Rejecting it
    // would fail the whole graph; the label logic falls back instead.
    const body = {
      status: true,
      result: {
        metric_name: "latency",
        metric_statistic: "p95",
        data: [],
        query_complete: true,
        query_status: "complete",
        query_sampled: false,
      },
    };

    expect(parseTraceGraphResponse(body).metric_statistic).toBe("p95");
    expect(() =>
      parseTraceGraphResponse({
        ...body,
        result: { ...body.result, metric_statistic: 95 },
      }),
    ).toThrow();
  });

  it("accepts exact graph gaps represented by nullable values", () => {
    const body = {
      status: true,
      result: {
        metric_name: "latency",
        data: [
          {
            timestamp: "2026-08-09T00:00:00Z",
            value: null,
            primary_traffic: null,
          },
        ],
        query_complete: true,
        query_status: "complete",
        query_sampled: false,
      },
    };

    expect(parseTraceGraphResponse(body)).toEqual(body.result);
  });

  it("drops only a blank-timestamp point from a skill-version cohort", () => {
    const bucket = "2026-11-01T00:00:00+00:00";
    const point = (timestamp, value) => ({
      timestamp,
      value,
      primary_traffic: 2,
      traces: 2,
      incomplete: 0,
    });
    const cohort = (version, data) => ({
      version_id: `00000000-0000-4000-8000-00000000000${version}`,
      label: `Help v${version}`,
      data,
    });
    const body = {
      status: true,
      result: {
        metric_name: "Latency",
        metric_statistic: "mean",
        split_by: "skill_version",
        data: [],
        series: [
          cohort(1, [point("", 999), point(bucket, 12)]),
          cohort(2, [point(bucket, 30)]),
        ],
        query_complete: true,
        query_status: "complete",
        query_sampled: false,
      },
    };

    expect(parseTraceGraphResponse(body).series).toEqual([
      cohort(1, [point(bucket, 12)]),
      cohort(2, [point(bucket, 30)]),
    ]);
    // A blank-timestamp point is still validated before it is dropped.
    expect(() =>
      parseTraceGraphResponse({
        ...body,
        result: {
          ...body.result,
          series: [cohort(1, [{ ...point("", 999), traces: "2" }])],
        },
      }),
    ).toThrow();
  });

  it("keeps voice-call list as the declared direct-body exception", () => {
    const body = {
      count: 0,
      count_is_lower_bound: false,
      total_pages: 0,
      current_page: 1,
      next: null,
      previous: null,
      results: [],
      config: [],
      has_more: false,
      next_cursor: null,
      query_complete: true,
      query_status: "complete",
    };

    expect(parseVoiceCallListResponse(body)).toEqual(body);
    expect(() => parseVoiceCallListResponse({ result: body })).toThrow();

    const validVoiceRow = {
      id: "t-1",
      trace_id: "t-1",
      project_id: "p-1",
      status: "completed",
      started_at: "2026-08-15T12:00:00Z",
      created_at: "2026-08-15T12:00:00Z",
      duration_seconds: 42,
      cost_cents: null,
      custom_voice_attr: "kept",
    };
    expect(
      parseVoiceCallListResponse({ ...body, count: 1, total_pages: 1, results: [validVoiceRow] }).results,
    ).toEqual([validVoiceRow]);

    for (const badOverride of [
      { phone_number: 12345 },
      { customer_name: 67890 },
      { call_summary: 999 },
      { ended_at: 1700000000 },
    ]) {
      expect(() =>
        parseVoiceCallListResponse({
          ...body,
          count: 1,
          total_pages: 1,
          results: [{ ...validVoiceRow, ...badOverride }],
        }),
      ).toThrow();
    }
  });

  it("requires the voice-detail success envelope", () => {
    const body = {
      status: true,
      result: {
        id: "trace-1",
        trace_id: "trace-1",
        project_id: "project-1",
        provider_call_id: null,
        phone_number: null,
        duration_seconds: null,
        cost_breakdown: null,
        transcript: [{ role: "user", content: "hello" }],
        messages: null,
        analysis_data: null,
        scenario_id: null,
        recording: {},
        recording_available: false,
        call_metadata: {},
        observation_span: [],
        eval_outputs: {},
        turn_count: 1,
        talk_ratio: null,
        agent_talk_percentage: null,
        bot_talk_pct: null,
        user_talk_pct: null,
        avg_agent_latency_ms: null,
        user_wpm: null,
        bot_wpm: null,
        user_interruption_count: null,
        ai_interruption_count: null,
      },
    };

    expect(parseVoiceCallDetailResponse(body)).toEqual(body.result);
    expect(() => parseVoiceCallDetailResponse(body.result)).toThrow();
    expect(() =>
      parseVoiceCallDetailResponse({
        count: 1,
        results: [body.result],
      }),
    ).toThrow();
  });

  it("preserves Axios transport metadata while canonicalizing the body", () => {
    expect(
      parseAxiosResult(
        { data: emptyObserveListBody, status: 200, headers: { etag: "v1" } },
        parseTraceObserveListResponse,
      ),
    ).toEqual({
      data: emptyObserveListBody.result,
      status: 200,
      headers: { etag: "v1" },
    });
  });
});
