// Synthetic wire envelopes only. No SDK, credential lookup or outbound request.
export const PNG =
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aB1sAAAAASUVORK5CYII=";
const wav = Buffer.alloc(46);
wav.write("RIFF");
wav.writeUInt32LE(38, 4);
wav.write("WAVEfmt ", 8);
wav.writeUInt32LE(16, 16);
wav.writeUInt16LE(1, 20);
wav.writeUInt16LE(1, 22);
wav.writeUInt32LE(8000, 24);
wav.writeUInt32LE(16000, 28);
wav.writeUInt16LE(2, 32);
wav.writeUInt16LE(16, 34);
wav.write("data", 36);
wav.writeUInt32LE(2, 40);
export const WAV = wav.toString("base64");

export function usageFields(kind, mode = "full", thinking = false, cost) {
  if (mode === "absent") return {};
  const names =
    kind === "anthropic"
      ? ["input_tokens", "output_tokens"]
      : kind === "gemini"
        ? ["promptTokenCount", "candidatesTokenCount"]
        : ["prompt_tokens", "completion_tokens"];
  const usage = {};
  if (mode !== "output") usage[names[0]] = mode === "zero" ? 0 : 7;
  if (mode !== "input") usage[names[1]] = mode === "zero" || thinking ? 0 : 7;
  if (kind === "gemini" && thinking) usage.thoughtsTokenCount = 7;
  if (["full", "zero"].includes(mode) && kind !== "anthropic")
    usage[kind === "gemini" ? "totalTokenCount" : "total_tokens"] =
      mode === "zero" ? 0 : 14;
  if (cost !== undefined) usage.cost = cost;
  return { [kind === "gemini" ? "usageMetadata" : "usage"]: usage };
}

const json = (res, body, extraHeaders) => {
  res.writeHead(200, { "Content-Type": "application/json", ...extraHeaders });
  res.end(JSON.stringify(body));
};
const start = (res, extraHeaders) =>
  res.writeHead(200, {
    "Content-Type": "text/event-stream",
    "Cache-Control": "no-cache",
    ...extraHeaders,
  });
const event = (res, type, body) =>
  res.write(`event: ${type}\ndata: ${JSON.stringify({ type, ...body })}\n\n`);

// The Omega runtime tells its model the time in a line of its own: in front of a
// person's message and behind a step's result, or as a text part there. No person
// wrote it, so the mock answers as if it was not there.
const CLOCK_LINE =
  /^\[Clock of the app, [^\]\n]*\]\n\n|\n\n\[Clock of the app, [^\]\n]*\]$/g;
const CLOCK_PART = /^\[Clock of the app, [^\]\n]*\]$/;

/** A message's content as it was written; the same value when it has no such line. */
export function withoutClock(content) {
  if (typeof content === "string") return content.replace(CLOCK_LINE, "");
  if (!Array.isArray(content)) return content;
  return content
    .filter((part) => part?.type !== "text" || !CLOCK_PART.test(part.text))
    .map((part) =>
      part?.type === "tool_result"
        ? { ...part, content: withoutClock(part.content) }
        : part,
    );
}

export function nativeReply(req, res, path, body, options = {}) {
  const { usage: mode, thinking, image, cost, served, extraHeaders } = options;
  if (path === "/v1/messages") {
    const model = served ?? body.model ?? "claude-fixture";
    const text = `echo: ${JSON.stringify(withoutClock(body.messages?.at(-1)?.content) ?? "")}`;
    const usage = usageFields("anthropic", mode, false, cost);
    const message = {
      id: "msg-e2e",
      type: "message",
      role: "assistant",
      model,
      content: [{ type: "text", text }],
      stop_reason: "end_turn",
      stop_sequence: null,
      ...usage,
    };
    if (!body.stream) {
      json(res, message, extraHeaders);
      return true;
    }
    start(res, extraHeaders);
    const initial = usage.usage ? { usage: { ...usage.usage } } : {};
    if (initial.usage && "output_tokens" in initial.usage)
      initial.usage.output_tokens = 0;
    event(res, "message_start", {
      message: { ...message, content: [], stop_reason: null, ...initial },
    });
    event(res, "content_block_start", {
      index: 0,
      content_block: { type: "text", text: "" },
    });
    event(res, "content_block_delta", {
      index: 0,
      delta: { type: "text_delta", text },
    });
    event(res, "content_block_stop", { index: 0 });
    const terminal =
      usage.usage && "output_tokens" in usage.usage
        ? { usage: { output_tokens: usage.usage.output_tokens } }
        : {};
    event(res, "message_delta", {
      delta: { stop_reason: "end_turn", stop_sequence: null },
      ...terminal,
    });
    event(res, "message_stop", {});
    res.end();
    return true;
  }
  const match =
    /^\/(?:v1|v1beta|v1beta1)\/(?:projects\/[^/]+\/locations\/[^/]+\/publishers\/google\/)?models\/([^/:]+):(generateContent|streamGenerateContent|predict)$/.exec(
      path,
    );
  if (!match) return false;
  const [, requested, action] = match;
  if (action === "predict") {
    if (!requested.startsWith("lyria")) return false;
    json(
      res,
      {
        predictions: [{ audioContent: WAV, mimeType: "audio/wav" }],
        model: served ?? requested,
        usage: { generations: 1, ...(cost !== undefined ? { cost } : {}) },
      },
      extraHeaders,
    );
    return true;
  }
  const parts = thinking
    ? []
    : image || /image/.test(requested)
      ? [{ inlineData: { mimeType: "image/png", data: PNG } }]
      : [{ text: "echo: gemini fixture" }];
  const response = {
    modelVersion: served ?? requested,
    candidates: [
      {
        index: 0,
        content: { role: "model", parts },
        finishReason: thinking ? "MAX_TOKENS" : "STOP",
      },
    ],
    ...usageFields("gemini", mode, thinking, cost),
  };
  if (action === "streamGenerateContent") {
    start(res, extraHeaders);
    res.write(`data: ${JSON.stringify(response)}\n\n`);
    res.end();
  } else json(res, response, extraHeaders);
  return true;
}

// Scoped `tool=<name>,args=<base64url JSON object>` directives (server.mjs).
const TOOL_NAME = /^[A-Za-z_][A-Za-z0-9_-]{0,63}$/;
const toolArguments = (value) => {
  if (!/^[A-Za-z0-9_-]{1,5462}$/.test(value)) return null;
  const text = Buffer.from(value, "base64url").toString("utf8");
  if (Buffer.from(text).toString("base64url") !== value) return null;
  if (Buffer.byteLength(text) > 4096) return null;
  try {
    const parsed = JSON.parse(text);
    return parsed && typeof parsed === "object" && !Array.isArray(parsed)
      ? text
      : null;
  } catch {
    return null;
  }
};

/** True when `key=value` is a well-formed tool or args directive. */
export function toolDirective(key, value) {
  if (key === "tool") return TOOL_NAME.test(value ?? "");
  return key === "args" && toolArguments(value ?? "") !== null;
}

/** Answers a /v1/chat/completions request for a scoped tool fixture and
 * returns true, or returns false to let the usual reply answer (no fixture, or
 * the request carries the fixture call's own result). Refuses a request that
 * does not declare the tool, forbids tools, or carries another call's result. */
export function answerToolCall(res, body, options, json) {
  if (!options.tool) return false;
  const refuse = (message) =>
    json(res, 400, { error: { message, type: "invalid_request_error" } }) ||
    true;
  const id = `call_${options.scenario}`;
  const declared = Array.isArray(body.tools) ? body.tools : [];
  if (body.tool_choice === "none") return refuse("tools are not allowed");
  if (!declared.some((t) => t?.function?.name === options.tool))
    return refuse(`tool ${options.tool} is not declared`);
  const results = (Array.isArray(body.messages) ? body.messages : []).filter(
    (m) => m?.role === "tool",
  );
  if (results.some((m) => m.tool_call_id !== id))
    return refuse("tool result does not match the call");
  if (results.length) return false;
  const model = options.served ?? body.model ?? "gpt-4o-mini";
  const usage = usageFields("openai", options.usage, false, options.cost);
  const call = {
    id,
    type: "function",
    function: { name: options.tool, arguments: toolArguments(options.args) },
  };
  if (!body.stream) {
    json(res, 200, {
      id: "chatcmpl-e2e",
      object: "chat.completion",
      model,
      choices: [
        {
          index: 0,
          message: { role: "assistant", content: null, tool_calls: [call] },
          finish_reason: "tool_calls",
        },
      ],
      ...usage,
    });
    return true;
  }
  start(res);
  const frame = (delta, finish = null, choices = undefined) =>
    res.write(
      `data: ${JSON.stringify({
        id: "chatcmpl-e2e",
        object: "chat.completion.chunk",
        model,
        choices: choices ?? [{ index: 0, delta, finish_reason: finish }],
        ...(choices ? usage : {}),
      })}\n\n`,
    );
  frame({ role: "assistant" });
  frame({ tool_calls: [{ index: 0, ...call }] });
  frame({}, "tool_calls");
  if (usage.usage) frame(null, null, []);
  res.write("data: [DONE]\n\n");
  res.end();
  return true;
}
