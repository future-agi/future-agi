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

// An items_v1 row whose full content could not be rebuilt lists that side
// under `content_unavailable`; the value there is only the stored preview.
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

  it("unit: blocks exactly the variables read from a marked side", () => {
    expect(
      findUnavailableMappedVariables(
        {
          q: "input",
          a: "output",
          childIn: "spans.0.input",
          childOut: "spans.0.output",
          label: "name",
        },
        traceDetail,
      ),
    ).toEqual(["q", "childOut"]);
  });

  it("unit: blocks a marked side read through span_attributes, not its metadata", () => {
    const spanDetail = {
      content_unavailable: ["input"],
      span_attributes: {
        "input.value": "input preview",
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
        spanDetail,
      ),
    ).toEqual(["q", "legacy"]);
  });

  it("unit: an inline row with no marker blocks nothing and resolves as before", () => {
    const { content_unavailable: _omit, ...inline } = traceDetail;
    const mapping = { q: "input", childOut: "spans.0.output" };
    expect(
      findUnavailableMappedVariables(mapping, {
        ...inline,
        spans: [{ ...inline.spans[0], content_unavailable: undefined }],
      }),
    ).toEqual([]);
    expect(resolveMappingFromRow(mapping, inline)).toEqual({
      q: "root input preview",
      childOut: "child output preview",
    });
  });

  it("unit: blocks a voice call's marked root and child sides", () => {
    const voiceDetail = {
      trace_id: "t1",
      input: "root input preview",
      observation_span: [
        {
          id: "root",
          parent_span_id: null,
          observation_type: "conversation",
          span_attributes: {},
          content_unavailable: ["input"],
        },
        {
          id: "turn-1",
          parent_span_id: "root",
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
          turnIn: "observation_span.1.input",
          turnOut: "observation_span.1.output",
        },
        voiceDetail,
      ),
    ).toEqual(["q", "turnIn"]);
  });

  // A whole span or collection is stringified with every side it holds.
  const wholeSpanDetail = (sides) => {
    const mark = sides ? { content_unavailable: sides } : {};
    return {
      trace_id: "t1",
      spans: [
        { id: "root", input: "root in", output: "root out", ...mark },
        { id: "llm", input: "llm in", output: "llm out" },
      ],
      observation_span: [
        { id: "root", parent_span_id: null, observation_type: "conversation" },
        {
          id: "turn-1",
          parent_span_id: "root",
          input: "turn in",
          output: "turn out",
          ...mark,
        },
      ],
    };
  };

  it.each(["spans.0", "spans", "observation_span.1", "observation_span"])(
    "unit: a whole span or collection (%s) reads every side it holds",
    (path) => {
      expect(
        findUnavailableMappedVariables(
          { whole: path },
          wholeSpanDetail(["output"]),
        ),
      ).toEqual(["whole"]);
      expect(
        findUnavailableMappedVariables({ whole: path }, wholeSpanDetail()),
      ).toEqual([]);
    },
  );

  it("unit: a whole span reads only the span it addresses", () => {
    const detail = wholeSpanDetail(["output"]);
    // spans.1 and observation_span.0 carry no marker of their own.
    expect(
      findUnavailableMappedVariables(
        { llm: "spans.1", root: "observation_span.0" },
        detail,
      ),
    ).toEqual([]);
  });

  it("unit: refuses a run mapped to a whole marked span before any request", async () => {
    const result = await executeEvalForRow({
      evalItem: { template_id: "tpl-1" },
      rowType: "Trace",
      currentRow: { trace_id: "t1" },
      spanDetail: wholeSpanDetail(["input"]),
      mapping: { whole: "spans.0" },
    });
    expect(result).toMatchObject({ ok: false, contentUnavailable: true });
    expect(POST).not.toHaveBeenCalled();
  });

  it("unit: blocks a row-field fallback when the list row marks that side", () => {
    const rowFields = [{ key: "input", colId: "input", raw: "row preview" }];
    expect(
      findUnavailableMappedVariables({ q: "input" }, {}, rowFields, {
        content_unavailable: ["input"],
      }),
    ).toEqual(["q"]);
    expect(
      findUnavailableMappedVariables({ q: "input" }, {}, rowFields, {}),
    ).toEqual([]);
  });

  it.each(["eval", "composite"])(
    "unit: refuses a %s run on a Trace row before any request",
    async (templateType) => {
      const result = await executeEvalForRow({
        evalItem: { template_id: "tpl-1", template_type: templateType },
        rowType: "Trace",
        currentRow: { trace_id: "t1" },
        spanDetail: traceDetail,
        mapping: { question: "input" },
      });
      expect(result).toMatchObject({
        ok: false,
        contentUnavailable: true,
        errorMessage: contentUnavailableRunMessage(["question"]),
      });
      expect(result.errorMessage).toContain("question");
      expect(POST).not.toHaveBeenCalled();
    },
  );

  it("unit: refuses a VoiceCall run mapped to a marked turn", async () => {
    const result = await executeEvalForRow({
      evalItem: { template_id: "tpl-1" },
      rowType: "VoiceCall",
      currentRow: { trace_id: "t1" },
      spanDetail: {
        trace_id: "t1",
        observation_span: [
          { id: "root", parent_span_id: null, observation_type: "conversation" },
          {
            id: "turn-1",
            parent_span_id: "root",
            output: "turn output preview",
            content_unavailable: ["output"],
          },
        ],
      },
      mapping: { answer: "observation_span.1.output" },
    });
    expect(result).toMatchObject({ ok: false, contentUnavailable: true });
    expect(POST).not.toHaveBeenCalled();
  });

  it("unit: still posts a full side of a row whose other side is marked", async () => {
    POST.mockResolvedValueOnce({ data: { status: true, result: { score: 1 } } });
    const result = await executeEvalForRow({
      evalItem: { template_id: "tpl-1", model: "turing_large" },
      rowType: "Trace",
      currentRow: { trace_id: "t1" },
      spanDetail: traceDetail,
      mapping: { answer: "output" },
    });
    expect(result.ok).toBe(true);
    // The path travels with the value: the server re-checks only that side.
    expect(POST).toHaveBeenCalledWith("/model-hub/eval-playground/", {
      template_id: "tpl-1",
      model: "turing_large",
      error_localizer: false,
      config: { mapping: { answer: "root output full" } },
      mapping_paths: { answer: "output" },
      trace_id: "t1",
    });
  });

  it("unit: sends a Span row's mapped paths with its span_context", async () => {
    POST.mockResolvedValueOnce({ data: { status: true, result: { score: 1 } } });
    const spanDetail = {
      ...VERIFIED_SPAN,
      input: "input preview",
      output: "output full",
      content_unavailable: ["input"],
    };
    const result = await executeEvalForRow({
      evalItem: { template_id: "tpl-1", model: "turing_large" },
      rowType: "Span",
      currentRow: VERIFIED_SPAN,
      spanDetail,
      mapping: { answer: "output" },
    });
    expect(result.ok).toBe(true);
    // The server refuses only the sides these paths read.
    expect(POST).toHaveBeenCalledWith("/model-hub/eval-playground/", {
      template_id: "tpl-1",
      model: "turing_large",
      error_localizer: false,
      config: { mapping: { answer: "output full" } },
      mapping_paths: { answer: "output" },
      span_context: spanDetail,
    });
  });

  it("unit: sends a composite run's mapped paths in its config", async () => {
    POST.mockResolvedValueOnce({ data: { status: true, result: {} } });
    await executeEvalForRow({
      evalItem: { template_id: "tpl-c", template_type: "composite" },
      rowType: "Trace",
      currentRow: { trace_id: "t1" },
      spanDetail: traceDetail,
      mapping: { answer: "output", childIn: "spans.0.input" },
    });
    expect(POST).toHaveBeenCalledWith(
      "/model-hub/eval-templates/tpl-c/composite/execute/",
      expect.objectContaining({
        mapping: { answer: "root output full", childIn: "child input full" },
        config: {
          mapping_paths: { answer: "output", childIn: "spans.0.input" },
        },
        trace_context: { trace_id: "t1" },
      }),
    );
  });
});

// An agent eval renders the whole span and loads it into its tools; a custom
// code eval hands every input to the user's code. Either reads a Span row's
// span_context whole, so a marked side refuses the run whatever is mapped.
// Keyed, as on the server, on the template's config.eval_type_id.
describe("agent and custom code evals read a Span row's context whole", () => {
  const markedSpan = {
    ...VERIFIED_SPAN,
    input: "input preview",
    output: "output full",
    content_unavailable: ["input"],
  };

  it.each([
    ["AgentEvaluator", "agent"],
    ["CustomCodeEval", "code"],
    ["", "agent"],
    [undefined, "Agent"],
  ])(
    "unit: an eval running %s (%s) refuses any marked side of the span",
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
          spanDetail: { ...VERIFIED_SPAN, content_unavailable: ["output"] },
        }),
      ).toEqual(["output"]);
    },
  );

  it("unit: only the posted span_context is read, never the list row", () => {
    // The list row was marked but the detail read returned full content:
    // the detail is what is posted, so nothing is refused.
    expect(
      findUnavailableWholeContextSides({
        evalTypeId: "AgentEvaluator",
        evalType: "agent",
        rowType: "spans",
        spanDetail: VERIFIED_SPAN,
        currentRow: { ...VERIFIED_SPAN, content_unavailable: ["output"] },
      }),
    ).toEqual([]);
  });

  it("unit: other evals and row types keep the per-variable rule", () => {
    for (const evalType of ["llm", "composite", "", null, undefined]) {
      expect(
        findUnavailableWholeContextSides({
          evalType,
          rowType: "Span",
          spanDetail: markedSpan,
        }),
      ).toEqual([]);
    }
    // A built-in function eval also has eval_type "code", and a custom
    // prompt eval may be tagged "agent": each reads only its mapped values.
    for (const [evalTypeId, evalType] of [
      ["Contains", "code"],
      ["Regex", "code"],
      ["CustomPromptEvaluator", "agent"],
    ]) {
      expect(
        findUnavailableWholeContextSides({
          evalTypeId,
          evalType,
          rowType: "Span",
          spanDetail: markedSpan,
        }),
      ).toEqual([]);
    }
    // Without its evaluator type, a code eval is left to the server (503).
    expect(
      findUnavailableWholeContextSides({
        evalType: "code",
        rowType: "Span",
        spanDetail: markedSpan,
      }),
    ).toEqual([]);
    expect(
      findUnavailableWholeContextSides({
        evalType: "agent",
        rowType: "Trace",
        spanDetail: markedSpan,
      }),
    ).toEqual([]);
  });

  it.each([
    ["evalType", { evalType: "agent" }],
    ["eval_type_id", { eval_type: "code", eval_type_id: "CustomCodeEval" }],
    [
      "evalTemplate.config.eval_type_id",
      {
        evalTemplate: {
          evalType: "code",
          config: { eval_type_id: "CustomCodeEval" },
        },
      },
    ],
  ])(
    "unit: refuses a run mapped to the full side before any request (%s)",
    async (_label, typed) => {
      const result = await executeEvalForRow({
        evalItem: { template_id: "tpl-1", model: "turing_large", ...typed },
        rowType: "Span",
        currentRow: VERIFIED_SPAN,
        spanDetail: markedSpan,
        mapping: { answer: "output" },
      });
      expect(result).toMatchObject({
        ok: false,
        contentUnavailable: true,
        errorMessage: contentUnavailableContextMessage(["input"]),
      });
      expect(POST).not.toHaveBeenCalled();
    },
  );

  it("unit: still posts an agent run on a full Span row", async () => {
    POST.mockResolvedValueOnce({ data: { status: true, result: { score: 1 } } });
    const result = await executeEvalForRow({
      evalItem: { template_id: "tpl-1", evalType: "agent" },
      rowType: "Span",
      currentRow: VERIFIED_SPAN,
      spanDetail: { ...VERIFIED_SPAN, input: "input full", output: "full" },
      mapping: {},
    });
    expect(result.ok).toBe(true);
    expect(POST).toHaveBeenCalledTimes(1);
  });

  it("unit: posts a built-in code eval on a marked Span row", async () => {
    // A built-in function eval has eval_type "code" too, but Contains reads
    // only its mapped value, here the full output; the server runs it under
    // the per-path rule.
    POST.mockResolvedValueOnce({ data: { status: true, result: { score: 1 } } });
    const result = await executeEvalForRow({
      evalItem: {
        template_id: "tpl-1",
        evalTemplate: {
          evalType: "code",
          config: { eval_type_id: "Contains" },
        },
      },
      rowType: "Span",
      currentRow: VERIFIED_SPAN,
      spanDetail: markedSpan,
      mapping: { answer: "output" },
    });
    expect(result.ok).toBe(true);
    expect(POST).toHaveBeenCalledTimes(1);
  });

  it("unit: leaves a composite's children to the server", async () => {
    POST.mockResolvedValueOnce({ data: { status: true, result: {} } });
    const result = await executeEvalForRow({
      evalItem: {
        template_id: "tpl-c",
        template_type: "composite",
        evalType: "agent",
      },
      rowType: "Span",
      currentRow: VERIFIED_SPAN,
      spanDetail: markedSpan,
      mapping: { answer: "output" },
    });
    expect(result.ok).toBe(true);
    expect(POST).toHaveBeenCalledTimes(1);
  });
});
