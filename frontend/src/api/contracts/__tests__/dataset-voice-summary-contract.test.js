import { describe, expect, it } from "vitest";
import { apiPath } from "src/api/contracts/api-surface";
import { OPENAPI_CONTRACT } from "src/api/contracts/openapi-contract.generated";
import { voiceRunStats } from "src/sections/common/Analysis/voiceSummaryModel";
import {
  findOpenApiEndpoint,
  validateContractedResponse,
} from "src/api/contracts/openapi-contract";

const template = "/model-hub/r4/datasets/{dataset_id}/voice-summary/";
const id = "11111111-1111-4111-8111-111111111111";
const config = {
  method: "get",
  url: `/model-hub/r4/datasets/${id}/voice-summary/`,
};
const sources = { recording: 0, provider: 0 };
const call = {
  row_id: id,
  row_no: 1,
  trial: 1,
  scenario: null,
  persona: null,
  call_id: null,
  depth: "full",
  acoustic_available: false,
  trials: ["error"],
  gaps: [],
  barge_in_stops_ms: [],
  wer_words: null,
  wer_edits: null,
  cost_usd: { total: 0, stt: null, llm: null, tts: null, telephony: null },
  duration_ms: null,
  talk_agent: null,
  ended_reason: null,
  recording_status: null,
  latency_source: null,
  failed_tool: false,
};
const success = (voice) => ({
  status: true,
  result: {
    dataset_id: id,
    voice,
    thresholds: {
      latency_p90_ms: 2000,
      kept_talking_ms: 1000,
      wer: 0.1,
      talk_ratio: [0.35, 0.65],
    },
    personas: [],
    sources,
    runs: [
      {
        run_id: id,
        label: "#1",
        name: "Voice run",
        tries: { total: 1, by_sha: [] },
        voice,
        ...(voice
          ? {
              depth: "full",
              provider: "livekit",
              provider_source: {
                text: "From LiveKit metrics",
                preview: false,
              },
              task_completion: { k: 0, n: 1 },
              latency_ms: null,
              latency_source: null,
              latency_sources: sources,
              stage_p50_ms: null,
              interruptions: null,
              wer: null,
              cost_per_call: 0,
              duration_p50_ms: null,
              calls: [call],
            }
          : {}),
      },
    ],
  },
});
const validationError = {
  status: false,
  type: "validation_error",
  code: "invalid",
  detail: "Enter valid run UUIDs.",
  result: "Enter valid run UUIDs.",
  message: "Enter valid run UUIDs.",
  error: "Enter valid run UUIDs.",
  attr: "runs",
  details: { runs: ["Enter valid run UUIDs."] },
};

const validate = (status, data) => {
  const result = validateContractedResponse({ config, status, data });
  expect(result.skipped).not.toBe(true);
  return result;
};

describe("dataset voice-summary generated contract", () => {
  it("registers the GET builder and the complete shared error contract", () => {
    expect(apiPath(template, { dataset_id: id })).toBe(config.url);
    expect(findOpenApiEndpoint(config.url, "get")?.template).toBe(template);
    const operation = OPENAPI_CONTRACT.endpoints[template].get;
    for (const status of [400, 401, 403, 404, 409, 503, 500]) {
      expect(operation.responses[String(status)]).toEqual({
        $ref: "#/definitions/ModelHubErrorResponse",
      });
    }
    const fields =
      OPENAPI_CONTRACT.definitions.ModelHubErrorResponse.properties;
    expect(Object.keys(fields).sort()).toEqual([
      "attr",
      "code",
      "detail",
      "details",
      "error",
      "message",
      "result",
      "status",
      "type",
    ]);
    expect(fields.details).toMatchObject({
      type: "object",
      additionalProperties: { type: "array", items: { type: "string" } },
    });
  });

  it.each([false, true])(
    "accepts the success envelope with voice=%s",
    (voice) => {
      expect(validate(200, success(voice)).ok).toBe(true);
    },
  );

  it("accepts observed acoustic facts alongside null-output failures", () => {
    const data = success(true);
    const run = data.result.runs[0];
    run.calls.push({
      ...call,
      row_no: 2,
      acoustic_available: true,
      trials: [1],
      gaps: [{ ms: 100, stt: 20, llm: 50, tts: 30, tool: false, turn: 1 }],
      wer_words: 3,
      wer_edits: 1,
      duration_ms: 5000,
      talk_agent: 0.6,
      recording_status: "ok",
      latency_source: "recording",
    });
    run.tries.total = 2;
    run.task_completion = { k: 1, n: 2 };
    run.latency_ms = { p50: 100, p90: 100, p99: 100, n: 1 };
    run.stage_p50_ms = { stt: 20, llm: 50, tts: 30 };
    run.interruptions = {
      caller_barge_ins: 0,
      agent_kept_talking: 0,
      avg_stop_ms: null,
    };
    expect(validate(200, data).ok).toBe(true);
    const stats = voiceRunStats(run, data.result);
    expect(stats.completion.k).toBe(1);
    expect(stats.completion.n).toBe(2);
    expect(stats.completion.rate).toBe(0.5);
    const failed = success(true);
    const failedStats = voiceRunStats(failed.result.runs[0], failed.result);
    expect(failedStats.completion.k).toBe(0);
    expect(failedStats.completion.n).toBe(1);
    expect(failedStats.completion.rate).toBe(0);
    expect(failedStats.p50).toBeNull();
  });

  it.each(["infra", null])(
    "retains an excluded %s attempt without changing the scored denominator",
    (outcome) => {
      const data = success(true);
      const run = data.result.runs[0];
      run.calls = [
        {
          ...call,
          trials: [1],
          acoustic_available: true,
          wer_words: 0,
          wer_edits: 0,
        },
        {
          ...call,
          row_no: 2,
          trials: [outcome],
          acoustic_available: outcome === null,
          wer_words: outcome === null ? 0 : null,
          wer_edits: outcome === null ? 0 : null,
        },
      ];
      run.tries.total = 2;
      run.task_completion = { k: 1, n: 1 };
      expect(validate(200, data).ok).toBe(true);
      const { completion } = voiceRunStats(run, data.result);
      expect({ k: completion.k, n: completion.n }).toEqual(run.task_completion);
      expect(completion.rate).toBe(1);
      expect(completion.excluded).toBe(1);
      expect(run.tries.total).toBe(2);
      expect(run.calls.map((c) => c.trials)).toEqual([[1], [outcome]]);
    },
  );

  it("requires an explicit acoustic availability flag", () => {
    const data = success(true);
    data.result.runs[0].calls = [{ ...call }];
    delete data.result.runs[0].calls[0].acoustic_available;
    expect(validate(200, data).ok).toBe(false);
    data.result.runs[0].calls[0].acoustic_available = "unknown";
    expect(validate(200, data).ok).toBe(false);
  });

  it("accepts field-validation details and refuses a malformed mapping", () => {
    expect(validate(400, validationError).ok).toBe(true);
    expect(
      validate(400, { ...validationError, details: { runs: "invalid" } }).ok,
    ).toBe(false);
    expect(
      validate(400, { ...validationError, details: { runs: [1] } }).ok,
    ).toBe(false);
  });

  it("rejects incomplete success envelopes and malformed call metrics", () => {
    expect(validate(200, { status: true }).ok).toBe(false);
    const data = success(true);
    data.result.runs[0].calls = [{ ...call, wer_edits: "unknown" }];
    expect(validate(200, data).ok).toBe(false);
  });
});
