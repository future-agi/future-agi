import axios, { endpoints } from "src/utils/axios";

import { readManagedRefusal } from "../utils/managedRefusals";

// One request through the gateway's test endpoint: Django creates a temporary
// key, sends one prompt through this gateway (a real request, billed and
// logged like any other), revokes the key and returns the gateway's status,
// headers and body. The model page's Try it and the Guardrails Test tab both
// send it; each reads the answer its own way. Try it can also stream it
// (test-playground-stream/): the same request, answered as server-sent
// events while the model writes (agentcc/services/playground_stream.py).

// The longest wait without any news from the model. The gateway ends a request
// after 5 minutes at the latest, and the server a few seconds later
// (gateway_client.py, TEST_ANSWER_TIMEOUT). Both say why, so the page waits
// longer than both.
const TEST_SILENCE_MS = 320000;
const SILENT_MESSAGE =
  "Nothing came from the gateway for 5 minutes, so this page stopped waiting.";

// A deployment without delegated calls refuses the test with this 409 code
// before any gateway call (agentcc/services/delegated_availability.py). The
// gateway read says so up front as delegated_playground_available: false.
export const TESTS_UNAVAILABLE_CODE = "feature_unavailable_733";

/**
 * Whether this release runs no test requests: the gateway read says so, or a
 * test was refused with TESTS_UNAVAILABLE_CODE (`facts` from
 * requestFailureFacts). An older server that sends no flag stays available.
 */
export function testsUnavailable(available, facts) {
  return available === false || facts?.code === TESTS_UNAVAILABLE_CODE;
}

// The sampling parameters the test endpoint takes; each is sent only when set.
export const TEST_PARAMS = ["temperature", "max_tokens", "top_p"];

export function gatewayTestBody({
  prompt,
  model,
  systemPrompt,
  params,
  tools,
  toolChoice,
}) {
  const body = { prompt: (prompt || "").trim() };
  if (model && model.trim()) body.model = model.trim();
  if (systemPrompt && systemPrompt.trim()) {
    body.system_prompt = systemPrompt.trim();
  }
  TEST_PARAMS.forEach((name) => {
    const raw = params?.[name];
    if (raw === "" || raw == null) return;
    const value = Number(raw);
    if (Number.isFinite(value)) body[name] = value;
  });
  if (Array.isArray(tools) && tools.length > 0) {
    body.tools = tools;
    if (toolChoice != null) body.tool_choice = toolChoice;
  }
  return body;
}

// Preserve the original envelope, including metadata and headers, for both
// consumers. Classifying a refusal never schedules or sends another request.
function withManagedRefusal(result) {
  const refusal = readManagedRefusal(result);
  return refusal ? { ...result, refusal } : result;
}

export async function sendGatewayTest(gatewayId, body) {
  try {
    const { data } = await axios.post(
      endpoints.gateway.testPlayground(gatewayId),
      body,
      { timeout: TEST_SILENCE_MS },
    );
    return withManagedRefusal(data?.result || data);
  } catch (error) {
    // Still a transport error: whether the model answered is not known.
    if (error?.code === "ECONNABORTED") error.message = SILENT_MESSAGE;
    throw error;
  }
}

/**
 * The complete server-sent events in `text`, as [{ event, data }] with data
 * parsed. The part after the last blank line is still arriving and is left
 * for the next read.
 */
export function parseEvents(text) {
  const blocks = String(text || "").split("\n\n");
  blocks.pop();
  const events = [];
  blocks.forEach((block) => {
    let event = "message";
    let data = "";
    block.split("\n").forEach((line) => {
      if (line.startsWith("event:")) event = line.slice(6).trim();
      else if (line.startsWith("data:")) data += line.slice(5).trim();
    });
    if (!data) return;
    try {
      const parsed = JSON.parse(data);
      events.push({
        event,
        data: event === "result" ? withManagedRefusal(parsed) : parsed,
      });
    } catch {
      // Not ours to read; the stream goes on.
    }
  });
  return events;
}

/**
 * The streamed test. `onEvents(events)` gets every event read so far each
 * time more arrives; the promise resolves with all of them. `signal` stops
 * the request (the server then revokes its key). There is no limit on the
 * whole answer, only on the time without a new piece of it.
 */
export async function streamGatewayTest(gatewayId, body, { onEvents, signal }) {
  const request = new AbortController();
  const stop = () => request.abort();
  if (signal?.aborted) stop();
  signal?.addEventListener("abort", stop, { once: true });
  let silent = false;
  let timer;
  const restartClock = () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      silent = true;
      stop();
    }, TEST_SILENCE_MS);
  };
  // The browser hands over the whole text each time. Only its new part is read.
  const events = [];
  let read = 0;
  const readNew = (text) => {
    const end = text.lastIndexOf("\n\n") + 2;
    if (end <= Math.max(read, 1)) return;
    events.push(...parseEvents(text.slice(read, end)));
    read = end;
  };

  restartClock();
  try {
    const { data } = await axios.post(
      endpoints.gateway.testPlaygroundStream(gatewayId),
      body,
      {
        // The clock above, not a limit on the whole answer.
        timeout: 0,
        signal: request.signal,
        // The browser's request keeps what has arrived in responseText.
        onDownloadProgress: (progress) => {
          restartClock();
          const text = progress?.event?.target?.responseText;
          if (typeof text !== "string") return;
          readNew(text);
          onEvents?.(events);
        },
      },
    );
    if (typeof data === "string") readNew(data);
    return events;
  } catch (error) {
    if (silent) throw new Error(SILENT_MESSAGE);
    throw error;
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", stop);
  }
}
