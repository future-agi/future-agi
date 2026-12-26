import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  buildAutoCtx,
  buildCompositeCtx,
  contentUnavailableContextMessage,
  contentUnavailableRunMessage,
  executeEvalForRow,
  findUnavailableMappedVariables,
  findUnavailableWholeContextSides,
  normalizeRowType,
  resolveMappingFromRow,
} from "../evalExecution";

// We mock the axios *module* used by the helper. The helper imports the
// default export and pushes `endpoints` through the same module, so both
// `axios.post` and `endpoints.develop.eval.*` resolve to the mock.
vi.mock("src/utils/axios", () => {
  const post = vi.fn();
  return {
    default: { post },
    endpoints: {
      develop: {
        eval: {
          evalPlayground: "/model-hub/eval-playground/",
          executeCompositeEval: (id) =>
            `/model-hub/eval-templates/${id}/composite/execute/`,
          executeCompositeEvalAdhoc:
            "/model-hub/eval-templates/composite/execute-adhoc/",
        },
      },
    },
  };
});

import axios from "src/utils/axios";

const POST = axios.post;
const VERIFIED_SPAN = {
  span_id: "s1",
  trace_id: "t1",
  project_id: "project-a",
  observation_type: "SPAN",
  service_name: "service-a",
  start_time: "2026-09-01T12:00:01.123456Z",
  _version: "18446744073709551614",
};

beforeEach(() => {
  POST.mockReset();
});

describe("normalizeRowType", () => {
  it.each([
    ["Span", "Span"],
    ["spans", "Span"],
    ["TRACE", "Trace"],
    ["traces", "Trace"],
    ["session", "Session"],
    ["sessions", "Session"],
    ["voicecall", "VoiceCall"],
    ["voice_calls", "VoiceCall"],
    ["voiceCalls", "VoiceCall"],
    [undefined, "Span"],
    [null, "Span"],
    ["nonsense", "Span"],
  ])("normalizes %p -> %p", (input, expected) => {
    expect(normalizeRowType(input)).toBe(expected);
  });
});

describe("buildAutoCtx", () => {
  const spanRow = { ...VERIFIED_SPAN, session_id: null };
  it("sends the verified Span context with no bare-ID refetch", () => {
    expect(
      buildAutoCtx({
        rowType: "Span",
        currentRow: spanRow,
        spanDetail: VERIFIED_SPAN,
      }),
    ).toEqual({
      span_context: VERIFIED_SPAN,
    });
  });
  it("sends only trace_id for Trace", () => {
    expect(buildAutoCtx({ rowType: "Trace", currentRow: spanRow })).toEqual({
      trace_id: "t1",
    });
  });
  it("sends only session_id for Session", () => {
    expect(
      buildAutoCtx({
        rowType: "Session",
        currentRow: { session_id: "sess1" },
      }),
    ).toEqual({ session_id: "sess1" });
  });
  it("sends trace_id for VoiceCall", () => {
    expect(
      buildAutoCtx({ rowType: "VoiceCall", currentRow: { trace_id: "t1" } }),
    ).toEqual({ trace_id: "t1" });
  });
  it("returns empty when currentRow is null", () => {
    expect(buildAutoCtx({ rowType: "Span", currentRow: null })).toEqual({});
  });
});

describe("buildCompositeCtx", () => {
  it("sends span_context = spanDetail for Span", () => {
    const spanDetail = { ...VERIFIED_SPAN, foo: "bar" };
    const currentRow = { ...VERIFIED_SPAN, span_id: "s1" };
    expect(
      buildCompositeCtx({ rowType: "Span", currentRow, spanDetail }),
    ).toEqual({ span_context: spanDetail });
  });
  it("sends trace_context = currentRow for Trace", () => {
    const row = { trace_id: "t1" };
    expect(
      buildCompositeCtx({ rowType: "Trace", currentRow: row, spanDetail: {} }),
    ).toEqual({ trace_context: row });
  });
  it("sends session_context = currentRow for Session", () => {
    const row = { session_id: "sess1" };
    expect(
      buildCompositeCtx({
        rowType: "Session",
        currentRow: row,
        spanDetail: null,
      }),
    ).toEqual({ session_context: row });
  });
  it("sends trace_context = currentRow for VoiceCall", () => {
    const row = { trace_id: "t1" };
    expect(
      buildCompositeCtx({
        rowType: "VoiceCall",
        currentRow: row,
        spanDetail: null,
      }),
    ).toEqual({ trace_context: row });
  });
});

describe("resolveMappingFromRow", () => {
  const spanDetail = {
    span_attributes: { input: { value: "hello" }, cost: 2 },
    name: "root-span",
  };

  it("resolves mapped variables via per-path walk (soft-flattened)", () => {
    const out = resolveMappingFromRow(
      { query: "input.value", label: "name" },
      spanDetail,
    );
    expect(out).toEqual({ query: "hello", label: "root-span" });
  });

  it("stringifies object values and skips unresolved/missing fields", () => {
    const out = resolveMappingFromRow(
      { blob: "input", gone: "does.not.exist", empty: "" },
      spanDetail,
    );
    expect(out).toEqual({ blob: JSON.stringify({ value: "hello" }) });
  });

  it("falls back to rowFields for non-detail columns", () => {
    const out = resolveMappingFromRow({ note: "annot_col" }, spanDetail, [
      { key: "annot_col", raw: "from-row" },
    ]);
    expect(out).toEqual({ note: "from-row" });
  });

  it("omits a non-string mapping value instead of throwing on it", () => {
    // Called out as a behaviour change: this used to throw out of the walker
    // and unmount the page. The variable is now simply absent, and the panel
    // labels it invalid so the owner can see which one to re-map.
    const out = resolveMappingFromRow(
      { bad: { value: "input.value" }, good: "input.value" },
      spanDetail,
    );
    expect(out).toEqual({ good: "hello" });
    expect("bad" in out).toBe(false);
  });
});

describe("executeEvalForRow — single eval", () => {
  it.each(["eval", "composite"])(
    "does not send a %s request for a mismatched physical winner",
    async (templateType) => {
      const result = await executeEvalForRow({
        evalItem: { template_id: "tpl-1", template_type: templateType },
        rowType: "Span",
        currentRow: VERIFIED_SPAN,
        spanDetail: { ...VERIFIED_SPAN, _version: "18446744073709551615" },
        mapping: {},
      });
      expect(result.ok).toBe(false);
      expect(POST).not.toHaveBeenCalled();
    },
  );

  it("posts to /eval-playground/ with autoCtx + resolved mapping for Span", async () => {
    POST.mockResolvedValueOnce({
      data: { status: true, result: { score: 1, log_id: "log-1" } },
    });
    const result = await executeEvalForRow({
      evalItem: { template_id: "tpl-1", model: "turing_large" },
      rowType: "Span",
      currentRow: { ...VERIFIED_SPAN, span_id: "s1", trace_id: "t1" },
      spanDetail: { ...VERIFIED_SPAN, input: { value: "hi" } },
      mapping: { question: "input.value" },
    });
    expect(POST).toHaveBeenCalledWith("/model-hub/eval-playground/", {
      template_id: "tpl-1",
      model: "turing_large",
      error_localizer: false,
      config: { mapping: { question: "hi" } },
      mapping_paths: { question: "input.value" },
      span_context: { ...VERIFIED_SPAN, input: { value: "hi" } },
    });
    expect(result).toMatchObject({
      ok: true,
      isComposite: false,
      logId: "log-1",
    });
  });

  it("uses mapping_paths and omits config.mapping for Session", async () => {
    POST.mockResolvedValueOnce({
      data: { status: true, result: { score: 0.5 } },
    });
    await executeEvalForRow({
      evalItem: { template_id: "tpl-1" },
      rowType: "Session",
      currentRow: { session_id: "sess1" },
      spanDetail: null,
      mapping: { input: "user_message_text" },
      singleEvalConfigExtras: {
        run_config: { data_injection: { messages: true } },
      },
    });
    expect(POST).toHaveBeenCalledWith("/model-hub/eval-playground/", {
      template_id: "tpl-1",
      model: "turing_large",
      error_localizer: false,
      config: { run_config: { data_injection: { messages: true } } },
      mapping_paths: { input: "user_message_text" },
      session_id: "sess1",
    });
  });

  it("does not trust an error payload carried by a successful response", async () => {
    POST.mockResolvedValueOnce({
      data: {
        status: false,
        result:
          "Code: 159. DB::Exception: Timeout exceeded; SELECT secret FROM spans",
      },
    });
    const result = await executeEvalForRow({
      evalItem: { template_id: "tpl-1" },
      rowType: "Span",
      currentRow: { ...VERIFIED_SPAN, span_id: "s1" },
      spanDetail: { ...VERIFIED_SPAN },
      mapping: {},
    });
    expect(result).toMatchObject({
      ok: false,
      errorMessage: "Evaluation failed. Please retry.",
    });
    expect(result.errorMessage).not.toContain("DB::Exception");
  });

  it("does not expose an untrusted thrown error message", async () => {
    POST.mockRejectedValueOnce({ message: "network down" });
    const result = await executeEvalForRow({
      evalItem: { template_id: "tpl-1" },
      rowType: "Span",
      currentRow: { ...VERIFIED_SPAN, span_id: "s1" },
      spanDetail: { ...VERIFIED_SPAN },
      mapping: {},
    });
    expect(result).toMatchObject({
      ok: false,
      errorMessage: "Failed to run evaluation. Please retry.",
    });
  });

  it("preserves a concise validation error from a safe response status", async () => {
    POST.mockRejectedValueOnce({
      response: {
        status: 400,
        data: { detail: "Map every required input before testing." },
      },
    });
    const result = await executeEvalForRow({
      evalItem: { template_id: "tpl-1" },
      rowType: "Span",
      currentRow: { ...VERIFIED_SPAN, span_id: "s1" },
      spanDetail: { ...VERIFIED_SPAN },
      mapping: {},
    });
    expect(result).toMatchObject({
      ok: false,
      errorMessage: "Map every required input before testing.",
    });
  });
});

describe("executeEvalForRow — voice call", () => {
  const callDetail = {
    id: "span-1",
    trace_id: "t1",
    status: "completed",
    call_type: "inbound",
    duration_seconds: 42,
    call_summary: "",
    ended_reason: "customer-ended-call",
    phone_number: "+15550100",
    recording_url: "https://recordings.example/call.wav",
    transcript: [
      { role: "bot", content: "How can I help?", time: 1 },
      { role: "user", content: "A table for two" },
      { role: "tool", content: "  " },
      { content: "Noted" },
    ],
  };
  const postedBody = async (evalItem, spanDetail = callDetail) => {
    POST.mockResolvedValueOnce({
      data: { status: true, result: { score: 1 } },
    });
    await executeEvalForRow({
      evalItem: { template_id: "tpl-1", ...evalItem },
      rowType: "voiceCalls",
      currentRow: { trace_id: "t1" },
      spanDetail,
      mapping: {},
    });
    return POST.mock.calls[0][1];
  };

  it("hands an agent eval the call as the task's run does", async () => {
    expect(await postedBody({ evalType: "agent" })).toEqual({
      template_id: "tpl-1",
      model: "turing_large",
      error_localizer: false,
      config: { mapping: {} },
      trace_id: "t1",
      // No id, phone number or recording.
      call_context: {
        status: "completed",
        call_type: "inbound",
        duration_seconds: 42,
        ended_reason: "customer-ended-call",
        message_count: 3,
        transcript: [
          { speaker: "agent", content: "How can I help?" },
          { speaker: "user", content: "A table for two" },
          { speaker: "unknown", content: "Noted" },
        ],
      },
    });
  });

  it.each([
    ["an LLM eval", { evalType: "llm" }, callDetail],
    [
      "an agent eval on a decision model",
      { evalType: "agent", model: "jev-latest" },
      callDetail,
    ],
    [
      "a call without a transcript",
      { evalType: "agent" },
      { ...callDetail, transcript: null },
    ],
  ])("sends no call for %s", async (_name, evalItem, spanDetail) => {
    expect(await postedBody(evalItem, spanDetail)).not.toHaveProperty(
      "call_context",
    );
  });
});

describe("executeEvalForRow — composite", () => {
  it("posts to /composite/execute/{id}/ with span_context for saved composite", async () => {
    POST.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          aggregation_enabled: true,
          aggregate_score: 0.8,
          summary: "looks good",
        },
      },
    });
    const spanDetail = { ...VERIFIED_SPAN, foo: "bar" };
    const result = await executeEvalForRow({
      evalItem: {
        template_id: "tpl-c",
        template_type: "composite",
        model: "turing_large",
      },
      rowType: "Span",
      currentRow: { ...VERIFIED_SPAN, span_id: "s1" },
      spanDetail,
      mapping: {},
    });
    expect(POST).toHaveBeenCalledWith(
      "/model-hub/eval-templates/tpl-c/composite/execute/",
      {
        mapping: {},
        model: "turing_large",
        error_localizer: false,
        config: {},
        span_context: spanDetail,
      },
    );
    expect(result).toMatchObject({
      ok: true,
      isComposite: true,
      output: 0.8,
      reason: "looks good",
    });
    expect(result.compositeResult).toEqual({
      aggregation_enabled: true,
      aggregate_score: 0.8,
      summary: "looks good",
    });
  });

  it("posts to /composite/execute-adhoc/ when compositeAdhocConfig is provided", async () => {
    POST.mockResolvedValueOnce({
      data: {
        status: true,
        result: { aggregation_enabled: false, summary: "n/a" },
      },
    });
    const compositeAdhocConfig = {
      child_template_ids: ["a", "b"],
      child_configs: {},
      aggregation_enabled: false,
      pass_threshold: 0.5,
    };
    await executeEvalForRow({
      evalItem: { model: "turing_large" }, // no template_type — adhoc forces composite
      rowType: "Trace",
      currentRow: { trace_id: "t1" },
      spanDetail: { ...VERIFIED_SPAN },
      mapping: {},
      compositeAdhocConfig,
    });
    expect(POST).toHaveBeenCalledWith(
      "/model-hub/eval-templates/composite/execute-adhoc/",
      expect.objectContaining({
        ...compositeAdhocConfig,
        model: "turing_large",
        error_localizer: false,
        config: {},
        trace_context: { trace_id: "t1" },
      }),
    );
  });

  it("aggregate_score is null when aggregation is disabled", async () => {
    POST.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          aggregation_enabled: false,
          aggregate_score: 0.4,
          summary: "",
        },
      },
    });
    const result = await executeEvalForRow({
      evalItem: { template_id: "tpl-c", template_type: "composite" },
      rowType: "Span",
      currentRow: { ...VERIFIED_SPAN, span_id: "s1" },
      spanDetail: { ...VERIFIED_SPAN },
      mapping: {},
    });
    expect(result.output).toBeNull();
  });
});

describe("executeEvalForRow — rate limit", () => {
  it("returns the server's 429 message for a row preview", async () => {
    const limit =
      "Evaluation rate limit reached. Wait for the usage window to reset before retrying.";
    POST.mockRejectedValueOnce({
      status: false,
      code: "rate_limited",
      message: limit,
      result: limit,
      statusCode: 429,
    });
    const result = await executeEvalForRow({
      evalItem: { template_id: "tpl-1" },
      rowType: "Span",
      currentRow: { ...VERIFIED_SPAN, span_id: "s1" },
      spanDetail: { ...VERIFIED_SPAN },
      mapping: {},
    });
    expect(result).toMatchObject({ ok: false, errorMessage: limit });
  });
});

describe("content_unavailable mapped values", () => {
  const traceDetail = {
    name: "root",
    input: "root input preview",
    output: "root output full",
    content_unavailable: ["input"],
    spans: [
      {
        name: "llm",
        input: "child input full",
        output: "child output preview",
        content_unavailable: ["output"],
      },
    ],
  };
  const traceMapping = {
    q: "input",
    a: "output",
    childIn: "spans.0.input",
    childOut: "spans.0.output",
    label: "name",
  };

  it("blocks exactly the variables read from a marked side", () => {
    expect(findUnavailableMappedVariables(traceMapping, traceDetail)).toEqual([
      "q",
      "childOut",
    ]);
  });

  it("reads span_attributes values against the span's sides, except mime_type", () => {
    const detail = {
      content_unavailable: ["input"],
      span_attributes: {
        "input.value": "attr input preview",
        "input.mime_type": "text/plain",
        "llm.model_name": "gpt-4o",
      },
    };
    expect(
      findUnavailableMappedVariables(
        {
          q: "input.value",
          mime: "input.mime_type",
          model: "llm.model_name",
          legacy: "span_attributes.input.value",
        },
        detail,
      ),
    ).toEqual(["q", "legacy"]);
  });

  it("blocks nothing on an unmarked row and resolves the same values as before", () => {
    const unmarked = {
      name: "root",
      input: "root input preview",
      output: "root output full",
      spans: [
        {
          name: "llm",
          input: "child input full",
          output: "child output preview",
        },
      ],
    };
    const expected = {
      q: "root input preview",
      a: "root output full",
      childIn: "child input full",
      childOut: "child output preview",
      label: "root",
    };
    expect(findUnavailableMappedVariables(traceMapping, unmarked)).toEqual([]);
    expect(resolveMappingFromRow(traceMapping, unmarked)).toEqual(expected);
    expect(resolveMappingFromRow(traceMapping, traceDetail)).toEqual(expected);
  });

  it("reads a voice call's bare paths against its root span's marker", () => {
    const voiceDetail = {
      input: "call input preview",
      output: "call output full",
      observation_span: [
        {
          span_id: "root",
          parent_span_id: null,
          observation_type: "conversation",
          input: "call input preview",
          output: "call output full",
          content_unavailable: ["input"],
        },
        {
          span_id: "turn-1",
          parent_span_id: "root",
          observation_type: "llm",
          input: "turn input preview",
          output: "turn output full",
          content_unavailable: ["input"],
        },
      ],
    };
    expect(
      findUnavailableMappedVariables(
        {
          q: "input",
          a: "output",
          turnIn: "observation_span.1.input",
          turnOut: "observation_span.1.output",
        },
        voiceDetail,
      ),
    ).toEqual(["q", "turnIn"]);
  });

  const collectionDetail = (marked) => ({
    name: "root",
    spans: [
      {
        name: "llm",
        input: "span input",
        output: "span output",
        ...(marked ? { content_unavailable: ["output"] } : {}),
      },
    ],
    observation_span: [
      {
        span_id: "root",
        observation_type: "conversation",
        input: "call input",
        output: "call output",
      },
      {
        span_id: "turn-1",
        parent_span_id: "root",
        input: "turn input",
        output: "turn output",
        ...(marked ? { content_unavailable: ["input"] } : {}),
      },
    ],
  });

  it.each(["spans.0", "spans", "observation_span.1", "observation_span"])(
    "mapping the whole %s reads every marked side it holds",
    (path) => {
      expect(
        findUnavailableMappedVariables({ whole: path }, collectionDetail(true)),
      ).toEqual(["whole"]);
      expect(
        findUnavailableMappedVariables(
          { whole: path },
          collectionDetail(false),
        ),
      ).toEqual([]);
    },
  );

  it("reads only the span a whole-span path addresses", () => {
    const detail = {
      spans: [
        {
          name: "marked",
          input: "a",
          output: "b preview",
          content_unavailable: ["output"],
        },
        { name: "full", input: "c", output: "d" },
      ],
      observation_span: [
        {
          span_id: "root",
          observation_type: "conversation",
          input: "e",
          output: "f",
        },
        {
          span_id: "turn-1",
          parent_span_id: "root",
          input: "g preview",
          output: "h",
          content_unavailable: ["input"],
        },
      ],
    };
    expect(
      findUnavailableMappedVariables(
        { one: "spans.1", root: "observation_span.0" },
        detail,
      ),
    ).toEqual([]);
  });

  it("refuses a Trace run mapped to a whole marked span without posting", async () => {
    const result = await executeEvalForRow({
      evalItem: { template_id: "tpl-1" },
      rowType: "Trace",
      currentRow: { trace_id: "t1" },
      spanDetail: traceDetail,
      mapping: { span: "spans.0" },
    });
    expect(result).toEqual({
      ok: false,
      isComposite: false,
      contentUnavailable: true,
      errorMessage: contentUnavailableRunMessage(["span"]),
    });
    expect(POST).not.toHaveBeenCalled();
  });

  it("blocks a row-field fallback only when the row marks that side", () => {
    const rowFields = [{ key: "input", colId: "input", raw: "row preview" }];
    expect(
      findUnavailableMappedVariables({ q: "input" }, {}, rowFields, {
        content_unavailable: ["input"],
      }),
    ).toEqual(["q"]);
    expect(
      findUnavailableMappedVariables({ q: "input" }, {}, rowFields, {
        content_unavailable: ["output"],
      }),
    ).toEqual([]);
    expect(
      findUnavailableMappedVariables({ q: "input" }, {}, rowFields, {}),
    ).toEqual([]);
  });

  it.each(["eval", "composite"])(
    "refuses a %s Trace run mapped to a marked side without posting",
    async (templateType) => {
      const result = await executeEvalForRow({
        evalItem: { template_id: "tpl-1", template_type: templateType },
        rowType: "Trace",
        currentRow: { trace_id: "t1" },
        spanDetail: traceDetail,
        mapping: { question: "input" },
      });
      expect(result).toEqual({
        ok: false,
        isComposite: templateType === "composite",
        contentUnavailable: true,
        errorMessage: contentUnavailableRunMessage(["question"]),
      });
      expect(result.errorMessage).toContain("question");
      expect(POST).not.toHaveBeenCalled();
    },
  );

  it("refuses a VoiceCall run mapped to a marked turn's output", async () => {
    const result = await executeEvalForRow({
      evalItem: { template_id: "tpl-1" },
      rowType: "VoiceCall",
      currentRow: { trace_id: "t1" },
      spanDetail: {
        input: "call input full",
        output: "call output full",
        observation_span: [
          {
            span_id: "root",
            observation_type: "conversation",
            input: "call input full",
            output: "call output full",
          },
          {
            span_id: "turn-1",
            parent_span_id: "root",
            input: "turn input full",
            output: "turn output preview",
            content_unavailable: ["output"],
          },
        ],
      },
      mapping: { answer: "observation_span.1.output" },
    });
    expect(result).toEqual({
      ok: false,
      isComposite: false,
      contentUnavailable: true,
      errorMessage: contentUnavailableRunMessage(["answer"]),
    });
    expect(POST).not.toHaveBeenCalled();
  });

  it("posts a full side of a row whose other side is marked", async () => {
    POST.mockResolvedValueOnce({
      data: { status: true, result: { score: 1 } },
    });
    const result = await executeEvalForRow({
      evalItem: { template_id: "tpl-1" },
      rowType: "Trace",
      currentRow: { trace_id: "t1" },
      spanDetail: traceDetail,
      mapping: { answer: "output" },
    });
    expect(POST).toHaveBeenCalledTimes(1);
    expect(POST).toHaveBeenCalledWith("/model-hub/eval-playground/", {
      template_id: "tpl-1",
      model: "turing_large",
      error_localizer: false,
      config: { mapping: { answer: "root output full" } },
      mapping_paths: { answer: "output" },
      trace_id: "t1",
    });
    expect(result).toMatchObject({ ok: true, isComposite: false });
  });

  it("posts mapping_paths with the full span_context of a marked Span row", async () => {
    POST.mockResolvedValueOnce({
      data: { status: true, result: { score: 1 } },
    });
    const spanDetail = {
      ...VERIFIED_SPAN,
      input: "span input preview",
      output: "span output full",
      content_unavailable: ["input"],
    };
    const result = await executeEvalForRow({
      evalItem: { template_id: "tpl-1" },
      rowType: "Span",
      currentRow: { ...VERIFIED_SPAN },
      spanDetail,
      mapping: { answer: "output" },
    });
    expect(POST).toHaveBeenCalledWith("/model-hub/eval-playground/", {
      template_id: "tpl-1",
      model: "turing_large",
      error_localizer: false,
      config: { mapping: { answer: "span output full" } },
      mapping_paths: { answer: "output" },
      span_context: spanDetail,
    });
    expect(result).toMatchObject({ ok: true, isComposite: false });
  });

  it("sends a composite run's mapping_paths in its config", async () => {
    POST.mockResolvedValueOnce({
      data: {
        status: true,
        result: { aggregation_enabled: false, summary: "" },
      },
    });
    const mapping = { answer: "output", childIn: "spans.0.input" };
    const result = await executeEvalForRow({
      evalItem: { template_id: "tpl-c", template_type: "composite" },
      rowType: "Trace",
      currentRow: { trace_id: "t1" },
      spanDetail: traceDetail,
      mapping,
    });
    expect(POST).toHaveBeenCalledWith(
      "/model-hub/eval-templates/tpl-c/composite/execute/",
      {
        mapping: { answer: "root output full", childIn: "child input full" },
        model: "turing_large",
        error_localizer: false,
        config: {
          mapping_paths: { answer: "output", childIn: "spans.0.input" },
        },
        trace_context: { trace_id: "t1" },
      },
    );
    expect(result).toMatchObject({ ok: true, isComposite: true });
    expect(mapping).toEqual({ answer: "output", childIn: "spans.0.input" });
  });
});

describe("agent and custom code evals read a Span row's context whole", () => {
  const markedSpan = {
    ...VERIFIED_SPAN,
    input: "span input preview",
    output: "span output full",
    content_unavailable: ["input"],
  };

  it.each([
    ["AgentEvaluator", "agent"],
    ["CustomCodeEval", "code"],
    ["", "agent"],
    [undefined, "Agent"],
  ])(
    "id %p with type %p reads the posted span's marked sides",
    (evalTypeId, evalType) => {
      expect(
        findUnavailableWholeContextSides({
          evalTypeId,
          evalType,
          rowType: "Span",
          spanDetail: markedSpan,
        }),
      ).toEqual(["input"]);
      expect(
        findUnavailableWholeContextSides({
          evalTypeId,
          evalType,
          rowType: "spans",
          spanDetail: {
            ...VERIFIED_SPAN,
            input: "span input full",
            output: "span output preview",
            content_unavailable: ["output"],
          },
        }),
      ).toEqual(["output"]);
    },
  );

  it("never reads the list row", () => {
    expect(
      findUnavailableWholeContextSides({
        evalTypeId: "AgentEvaluator",
        evalType: "agent",
        rowType: "Span",
        spanDetail: {
          ...VERIFIED_SPAN,
          input: "span input full",
          output: "span output full",
        },
        currentRow: {
          ...VERIFIED_SPAN,
          content_unavailable: ["input", "output"],
        },
      }),
    ).toEqual([]);
  });

  it.each(["llm", "composite", "", null, undefined])(
    "type %p without an id keeps the per-variable rule",
    (evalType) => {
      expect(
        findUnavailableWholeContextSides({
          evalType,
          rowType: "Span",
          spanDetail: markedSpan,
        }),
      ).toEqual([]);
    },
  );

  it.each([
    ["Contains", "code"],
    ["Regex", "code"],
    ["CustomPromptEvaluator", "agent"],
  ])(
    "id %p (type %p) keeps the per-variable rule",
    (evalTypeId, evalType) => {
      expect(
        findUnavailableWholeContextSides({
          evalTypeId,
          evalType,
          rowType: "Span",
          spanDetail: markedSpan,
        }),
      ).toEqual([]);
    },
  );

  it("leaves a code eval without its id to the server", () => {
    expect(
      findUnavailableWholeContextSides({
        evalType: "code",
        rowType: "Span",
        spanDetail: markedSpan,
      }),
    ).toEqual([]);
  });

  it("does not apply the whole-span rule to a Trace row", () => {
    expect(
      findUnavailableWholeContextSides({
        evalTypeId: "AgentEvaluator",
        evalType: "agent",
        rowType: "Trace",
        spanDetail: markedSpan,
      }),
    ).toEqual([]);
  });

  it.each([
    ["evalType agent", { evalType: "agent" }],
    [
      "eval_type_id CustomCodeEval",
      { eval_type: "code", eval_type_id: "CustomCodeEval" },
    ],
    [
      "evalTemplate config CustomCodeEval",
      {
        evalTemplate: {
          evalType: "code",
          config: { eval_type_id: "CustomCodeEval" },
        },
      },
    ],
  ])(
    "refuses a marked Span run for %s even when mapped to the full side",
    async (_label, shape) => {
      const result = await executeEvalForRow({
        evalItem: { template_id: "tpl-1", ...shape },
        rowType: "Span",
        currentRow: { ...VERIFIED_SPAN },
        spanDetail: markedSpan,
        mapping: { answer: "output" },
      });
      expect(result).toEqual({
        ok: false,
        isComposite: false,
        contentUnavailable: true,
        errorMessage: contentUnavailableContextMessage(["input"]),
      });
      expect(POST).not.toHaveBeenCalled();
    },
  );

  it("posts an agent run on a full Span row", async () => {
    POST.mockResolvedValueOnce({
      data: { status: true, result: { score: 1 } },
    });
    const result = await executeEvalForRow({
      evalItem: {
        template_id: "tpl-1",
        evalType: "agent",
        evalTypeId: "AgentEvaluator",
      },
      rowType: "Span",
      currentRow: { ...VERIFIED_SPAN },
      spanDetail: {
        ...VERIFIED_SPAN,
        input: "span input full",
        output: "span output full",
      },
      mapping: { answer: "output" },
    });
    expect(POST).toHaveBeenCalledTimes(1);
    expect(result).toMatchObject({ ok: true, isComposite: false });
  });

  it("posts a built-in Contains code eval on a marked Span row mapped to the full side", async () => {
    POST.mockResolvedValueOnce({
      data: { status: true, result: { score: 1 } },
    });
    const result = await executeEvalForRow({
      evalItem: {
        template_id: "tpl-1",
        eval_type: "code",
        eval_type_id: "Contains",
      },
      rowType: "Span",
      currentRow: { ...VERIFIED_SPAN },
      spanDetail: markedSpan,
      mapping: { answer: "output" },
    });
    expect(POST).toHaveBeenCalledTimes(1);
    expect(POST).toHaveBeenCalledWith(
      "/model-hub/eval-playground/",
      expect.objectContaining({
        config: { mapping: { answer: "span output full" } },
        mapping_paths: { answer: "output" },
        span_context: markedSpan,
      }),
    );
    expect(result).toMatchObject({ ok: true, isComposite: false });
  });

  it("posts a composite on a marked Span row (its children are checked by the server)", async () => {
    POST.mockResolvedValueOnce({
      data: {
        status: true,
        result: { aggregation_enabled: false, summary: "" },
      },
    });
    const result = await executeEvalForRow({
      evalItem: {
        template_id: "tpl-c",
        template_type: "composite",
        evalType: "agent",
      },
      rowType: "Span",
      currentRow: { ...VERIFIED_SPAN },
      spanDetail: markedSpan,
      mapping: { answer: "output" },
    });
    expect(POST).toHaveBeenCalledTimes(1);
    expect(POST).toHaveBeenCalledWith(
      "/model-hub/eval-templates/tpl-c/composite/execute/",
      expect.objectContaining({
        mapping: { answer: "span output full" },
        config: { mapping_paths: { answer: "output" } },
        span_context: markedSpan,
      }),
    );
    expect(result).toMatchObject({ ok: true, isComposite: true });
  });
});
