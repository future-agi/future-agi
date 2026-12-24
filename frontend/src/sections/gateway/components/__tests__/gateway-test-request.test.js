import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import guardrailTestTab from "../../guardrails/test/GuardrailTestTab.jsx?raw";
import {
  gatewayTestBody,
  sendGatewayTest,
  streamGatewayTest,
} from "../gateway-test-request";

const { post } = vi.hoisted(() => ({ post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, post } };
});

// The model page's Try it and the Guardrails Test tab send the same request
// to the gateway's test endpoint (Django creates a temporary key, sends one
// prompt and returns the gateway's status, headers and body). It is built and
// sent in one place; each page reads the answer its own way.
describe("the gateway test request", () => {
  // In braces: a returned mock would run once more, as the test's cleanup.
  beforeEach(() => {
    post.mockReset();
  });

  it("sends the trimmed prompt, and the model and system prompt only when given", () => {
    expect(
      gatewayTestBody({
        prompt: "  Hello ",
        model: " gpt-4o-mini ",
        systemPrompt: " Be brief. ",
      }),
    ).toEqual({
      prompt: "Hello",
      model: "gpt-4o-mini",
      system_prompt: "Be brief.",
    });
    expect(
      gatewayTestBody({ prompt: "Hello", model: "  ", systemPrompt: "" }),
    ).toEqual({ prompt: "Hello" });
  });

  it("posts once to this gateway's test endpoint and returns its result", async () => {
    const result = { status_code: 200, body: {} };
    post.mockResolvedValue({ data: { result } });
    await expect(sendGatewayTest("gw-1", { prompt: "Hi" })).resolves.toBe(
      result,
    );
    expect(post).toHaveBeenCalledTimes(1);
    expect(post.mock.calls[0][0]).toBe(
      "/agentcc/gateways/gw-1/test-playground/",
    );
    expect(post.mock.calls[0][1]).toEqual({ prompt: "Hi" });
    // Longer than the gateway (300 s) and the server (310 s) take: both say why
    // they stopped.
    expect(post.mock.calls[0][2].timeout).toBeGreaterThan(310000);
  });

  it("says in plain words that no answer came", async () => {
    post.mockRejectedValue(
      Object.assign(new Error("timeout of 320000ms exceeded"), {
        code: "ECONNABORTED",
      }),
    );
    const error = await sendGatewayTest("gw-1", { prompt: "Hi" }).catch(
      (e) => e,
    );
    expect(error.message).toBe(
      "Nothing came from the gateway for 5 minutes, so this page stopped waiting.",
    );
    // Still a transport error: whether the model answered is not known.
    expect(error.code).toBe("ECONNABORTED");
  });

  it("reads an answer that is not wrapped in result", async () => {
    post.mockResolvedValue({ data: { status_code: 403 } });
    // A refusal also carries the console's explanation of the failure.
    await expect(
      sendGatewayTest("gw-1", { prompt: "Hi" }),
    ).resolves.toMatchObject({ status_code: 403 });
  });

  it.each([["the Guardrails Test tab", guardrailTestTab]])(
    "%s sends it through the shared request",
    (_name, source) => {
      expect(source).toMatch(/gateway-test-request/);
      expect(source).not.toMatch(/testPlayground\(/);
    },
  );
});

describe("the streamed gateway test request", () => {
  const frame = (n) => `event: delta\ndata: {"content":"${n} "}\n\n`;
  const progress = (responseText) => ({ event: { target: { responseText } } });
  // A request that stays open until it is stopped, as the browser's does.
  const openRequest = () => {
    const request = {};
    post.mockImplementation((_url, _body, config) => {
      request.config = config;
      return new Promise((resolve, reject) => {
        request.end = (data) => resolve({ data });
        config.signal.addEventListener("abort", () =>
          reject(
            Object.assign(new Error("canceled"), { code: "ERR_CANCELED" }),
          ),
        );
      });
    });
    return request;
  };

  beforeEach(() => {
    post.mockReset();
    vi.useFakeTimers();
  });
  afterEach(() => vi.useRealTimers());

  it("goes on for as long as pieces arrive, and reads each piece once", async () => {
    const request = openRequest();
    const parse = vi.spyOn(JSON, "parse");
    const seen = [];
    const done = streamGatewayTest(
      "gw-1",
      {},
      {
        onEvents: (events) => seen.push(events.length),
      },
    );
    expect(request.config.timeout).toBe(0);
    let text = "";
    for (let n = 1; n <= 20; n += 1) {
      await vi.advanceTimersByTimeAsync(60000);
      // Half a piece waits for its other half.
      request.config.onDownloadProgress(progress(text + frame(n).slice(0, 9)));
      text += frame(n);
      request.config.onDownloadProgress(progress(text));
    }
    request.end(text);
    const events = await done;
    expect(events.map((e) => e.data.content).join("")).toBe(
      Array.from({ length: 20 }, (_, n) => `${n + 1} `).join(""),
    );
    expect(seen.at(-1)).toBe(20);
    expect(parse).toHaveBeenCalledTimes(20);
    parse.mockRestore();
  });

  it("stops after 5 minutes without a new piece, and says so", async () => {
    const request = openRequest();
    const done = streamGatewayTest("gw-1", {}, {});
    const failed = expect(done).rejects.toThrow(
      "Nothing came from the gateway for 5 minutes, so this page stopped waiting.",
    );
    await vi.advanceTimersByTimeAsync(200000);
    request.config.onDownloadProgress(progress(frame(1)));
    await vi.advanceTimersByTimeAsync(310000);
    expect(request.config.signal.aborted).toBe(false);
    await vi.advanceTimersByTimeAsync(10000);
    expect(request.config.signal.aborted).toBe(true);
    await failed;
  });

  it("stops when the person stops it", async () => {
    openRequest();
    const person = new AbortController();
    const done = streamGatewayTest("gw-1", {}, { signal: person.signal });
    const failed = expect(done).rejects.toMatchObject({ code: "ERR_CANCELED" });
    person.abort();
    await failed;
    expect(vi.getTimerCount()).toBe(0);
  });
});
