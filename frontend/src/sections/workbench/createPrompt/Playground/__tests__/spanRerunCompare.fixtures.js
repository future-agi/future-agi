// Recorded shapes, trimmed: GET /tracer/trace/{id}/?project_id=… (the trace
// drawer's span detail read) for a one-call OpenAI trace, and the
// run_prompt stream frames a one-row Playground run sends when it completes.

export const SOURCE = {
  spanId: "6f1c2a9e-llm-span",
  traceId: "0af76519-16cd-43dd-8448-eb211c80319c",
  projectId: "b2d6c3f4-project",
};

export const llmSpan = {
  id: SOURCE.spanId,
  trace: SOURCE.traceId,
  project: SOURCE.projectId,
  name: "ChatCompletion",
  observation_type: "llm",
  parent_span_id: null,
  start_time: "2026-11-17T09:12:03.120000Z",
  end_time: "2026-11-17T09:12:04.520000Z",
  model: "gpt-4o-mini",
  provider: "openai",
  status: "OK",
  input: JSON.stringify({
    messages: [
      { role: "system", content: "You are a terse assistant." },
      { role: "user", content: "Name the capital of France." },
    ],
  }),
  output: JSON.stringify({
    role: "assistant",
    content: "Paris is the capital of France.",
  }),
  latency_ms: 1400,
  prompt_tokens: 21,
  completion_tokens: 8,
  total_tokens: 29,
  cost: 0.000012,
  span_attributes: {
    "llm.model_name": "gpt-4o-mini",
    "llm.provider": "openai",
    "llm.input_messages.0.message.role": "system",
    "llm.input_messages.0.message.content": "You are a terse assistant.",
    "llm.input_messages.1.message.role": "user",
    "llm.input_messages.1.message.content": "Name the capital of France.",
    "http.request.header.authorization": "Bearer sk-live-SECRET-DO-NOT-SHOW",
  },
};

export const traceDetail = {
  trace: { id: SOURCE.traceId, project: SOURCE.projectId, tags: [] },
  observation_spans: [{ observation_span: llmSpan, children: [] }],
};

// The span with no recorded metrics (an SDK that drops usage and cost).
export const traceDetailNoMetrics = {
  trace: { id: SOURCE.traceId, project: SOURCE.projectId, tags: [] },
  observation_spans: [
    {
      observation_span: {
        ...llmSpan,
        latency_ms: null,
        prompt_tokens: null,
        completion_tokens: null,
        total_tokens: null,
        cost: null,
      },
      children: [],
    },
  ],
};

// What the Playground keeps for a completed run (WorkbenchProvider results[0]).
export const completedRun = {
  output: [
    {
      id: "r1",
      text: "Paris.",
      status: "completed",
      metadata: {
        cost: 0.000009,
        tokens: 24,
        promptTokens: 20,
        completionTokens: 4,
        responseTime: 820,
        responseTimeUnit: "ms",
      },
      outputFormat: "string",
    },
  ],
  isAnimating: false,
};

// run_prompt `completed` frame metadata, as model_hub's run sends it.
export const completedFrameMetadata = {
  usage: { prompt_tokens: 20, completion_tokens: 4, total_tokens: 24 },
  cost: {
    total_cost: 0.000009,
    prompt_cost: 0.000003,
    completion_cost: 0.000006,
  },
  response_time: 820,
  response_time_unit: "ms",
};
