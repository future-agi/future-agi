// The parent side of embed.reauth / embed.reauthed: the host answers a step-up
// request from the Console's current document only, one at a time, within a
// bound, and sends nothing when the document changes.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createEmbedBridge } from "../bridge";

const CHILD = "http://127.0.0.1:4191";
const OTHER = "http://127.0.0.1:4192";
const DOC_A = "AAECAwQFBgcICQoLDA0ODw";
const DOC_B = "m4gLqkrE04O3BMKxGKKPFg";
const REQ_1 = "00112233445566778899aabbccddeeff";
const REQ_2 = "ffeeddccbbaa99887766554433221100";
const TOKEN = "omega_delegate_fixture.token";

const hello = (doc = DOC_A) => ({
  type: "embed.hello",
  protocol: "omega-embed/1",
  doc,
});
const gate = (state, doc = DOC_A) => ({ type: "embed.gate", state, doc });
const reauth = (overrides = {}) => ({
  type: "embed.reauth",
  protocol: "omega-embed/1",
  doc: DOC_A,
  request: REQ_1,
  reason: "commands.run",
  ...overrides,
});
const settle = () => vi.advanceTimersByTimeAsync(0);

describe("parent embed.reauthed", () => {
  let frame;
  let other;
  let posted;
  let events;
  let bridge;

  const start = (onReauth, options = {}) => {
    bridge = createEmbedBridge({
      expectedOrigin: CHILD,
      getFrameWindow: () => frame.contentWindow,
      getToken: () => "tok_fixture",
      requireDoc: true,
      onReauth,
      onEvent: (event) => events.push(event),
      ...options,
    });
  };
  const send = (data, { source = frame.contentWindow, origin = CHILD } = {}) =>
    window.dispatchEvent(new MessageEvent("message", { data, source, origin }));
  const connect = async (doc = DOC_A) => {
    send(hello(doc));
    await settle();
    send(gate("ready", doc));
    await settle();
  };
  const ask = async (data = reauth(), from = {}) => {
    send(data, from);
    await settle();
  };
  const answers = () =>
    posted
      .filter((entry) => entry.message.type === "embed.reauthed")
      .map((entry) => entry);

  beforeEach(() => {
    vi.useFakeTimers();
    frame = document.createElement("iframe");
    other = document.createElement("iframe");
    document.body.append(frame, other);
    posted = [];
    events = [];
    vi.spyOn(frame.contentWindow, "postMessage").mockImplementation(
      (message, targetOrigin) => posted.push({ message, targetOrigin }),
    );
  });

  afterEach(() => {
    bridge?.dispose();
    frame.remove();
    other.remove();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("asks the prompt once and answers done with the token, doc and request echoed, at the frame's origin", async () => {
    const onReauth = vi.fn(async () => ({ state: "done", token: TOKEN }));
    start(onReauth);
    await connect();

    await ask();

    expect(onReauth).toHaveBeenCalledTimes(1);
    expect(onReauth.mock.calls[0][0].reason).toBe("commands.run");
    expect(onReauth.mock.calls[0][0].signal).toBeInstanceOf(AbortSignal);
    expect(answers()).toEqual([
      {
        message: {
          type: "embed.reauthed",
          doc: DOC_A,
          request: REQ_1,
          state: "done",
          token: TOKEN,
        },
        targetOrigin: CHILD,
      },
    ]);
  });

  it("answers cancelled and failed with no token field", async () => {
    for (const state of ["cancelled", "failed"]) {
      posted.length = 0;
      bridge?.dispose();
      start(vi.fn(async () => ({ state, token: TOKEN })));
      await connect();
      await ask();
      expect(answers().map((entry) => entry.message)).toEqual([
        { type: "embed.reauthed", doc: DOC_A, request: REQ_1, state },
      ]);
      await vi.advanceTimersByTimeAsync(31_000);
    }
  });

  it("answers failed when done comes without a usable token", async () => {
    for (const token of [undefined, "", 7]) {
      posted.length = 0;
      bridge?.dispose();
      start(vi.fn(async () => ({ state: "done", token })));
      await connect();
      await ask();
      expect(answers().map((entry) => entry.message)).toEqual([
        { type: "embed.reauthed", doc: DOC_A, request: REQ_1, state: "failed" },
      ]);
    }
  });

  it("answers failed when the prompt throws", async () => {
    start(
      vi.fn(async () => {
        throw new Error("boom");
      }),
    );
    await connect();
    await ask();
    expect(answers().map((entry) => entry.message.state)).toEqual(["failed"]);
  });

  it("ignores a request from another window, another origin or another doc, with no prompt and no answer", async () => {
    const onReauth = vi.fn(async () => ({ state: "done", token: TOKEN }));
    start(onReauth);
    await connect();

    await ask(reauth(), { source: other.contentWindow });
    await ask(reauth(), { origin: OTHER });
    await ask(reauth({ doc: DOC_B }));

    expect(onReauth).not.toHaveBeenCalled();
    expect(answers()).toEqual([]);
  });

  it("ignores a request whose request id is not 128-bit hex, or that carries extra fields", async () => {
    const onReauth = vi.fn(async () => ({ state: "done", token: TOKEN }));
    start(onReauth);
    await connect();

    for (const request of [
      "short",
      REQ_1.toUpperCase(),
      `${REQ_1}0`,
      7,
      undefined,
    ]) {
      await ask(reauth({ request }));
    }
    await ask(reauth({ token: TOKEN }));
    await ask(reauth({ protocol: "omega-embed/2" }));

    expect(onReauth).not.toHaveBeenCalled();
    expect(answers()).toEqual([]);
  });

  it("ignores a request before the session is open or without a handler", async () => {
    const onReauth = vi.fn(async () => ({ state: "done", token: TOKEN }));
    start(onReauth);
    await ask(); // no hello yet
    expect(onReauth).not.toHaveBeenCalled();

    bridge.dispose();
    start(undefined);
    await connect();
    await ask();
    expect(answers()).toEqual([]);
  });

  it("ignores a second request for the same doc while one is outstanding", async () => {
    let finish;
    const onReauth = vi.fn(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    start(onReauth);
    await connect();

    await ask(reauth({ request: REQ_1 }));
    await ask(reauth({ request: REQ_2 }));
    expect(onReauth).toHaveBeenCalledTimes(1);

    finish({ state: "done", token: TOKEN });
    await settle();
    expect(answers().map((entry) => entry.message.request)).toEqual([REQ_1]);
  });

  it("answers an unknown reason failed at once, without a prompt, and takes the next request", async () => {
    const onReauth = vi.fn(async () => ({ state: "done", token: TOKEN }));
    start(onReauth);
    await connect();

    await ask(reauth({ reason: "deployments.delete" }));
    expect(onReauth).not.toHaveBeenCalled();
    expect(answers().map((entry) => entry.message)).toEqual([
      { type: "embed.reauthed", doc: DOC_A, request: REQ_1, state: "failed" },
    ]);

    await ask(reauth({ request: REQ_2 }));
    expect(onReauth).toHaveBeenCalledTimes(1);
  });

  it("answers failed after 300 s with no answer, aborts the prompt, and drops a late answer", async () => {
    let finish;
    let signal;
    start(
      vi.fn((context) => {
        ({ signal } = context);
        return new Promise((resolve) => {
          finish = resolve;
        });
      }),
    );
    await connect();
    await ask();

    await vi.advanceTimersByTimeAsync(299_000);
    expect(answers()).toEqual([]);
    await vi.advanceTimersByTimeAsync(1_000);
    expect(answers().map((entry) => entry.message.state)).toEqual(["failed"]);
    expect(signal.aborted).toBe(true);

    finish({ state: "done", token: TOKEN });
    await settle();
    expect(answers()).toHaveLength(1);
  });

  it("answers failed without a prompt for 30 s after a cancelled answer, then prompts again", async () => {
    const onReauth = vi.fn(async () => ({ state: "cancelled" }));
    start(onReauth);
    await connect();
    await ask(reauth({ request: REQ_1 }));
    expect(onReauth).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(10_000);
    await ask(reauth({ request: REQ_2 }));
    expect(onReauth).toHaveBeenCalledTimes(1);
    expect(answers().map((entry) => entry.message)).toEqual([
      {
        type: "embed.reauthed",
        doc: DOC_A,
        request: REQ_1,
        state: "cancelled",
      },
      { type: "embed.reauthed", doc: DOC_A, request: REQ_2, state: "failed" },
    ]);

    await vi.advanceTimersByTimeAsync(20_001);
    await ask(reauth({ request: REQ_1 }));
    expect(onReauth).toHaveBeenCalledTimes(2);
  });

  it("does not start a quiet period after done or failed", async () => {
    const onReauth = vi
      .fn()
      .mockResolvedValueOnce({ state: "failed" })
      .mockResolvedValueOnce({ state: "done", token: TOKEN });
    start(onReauth);
    await connect();
    await ask(reauth({ request: REQ_1 }));
    await ask(reauth({ request: REQ_2 }));
    expect(onReauth).toHaveBeenCalledTimes(2);
  });

  it("sends nothing, to either document, when the doc changes while the prompt runs", async () => {
    let finish;
    let signal;
    const onReauth = vi.fn((context) => {
      ({ signal } = context);
      return new Promise((resolve) => {
        finish = resolve;
      });
    });
    start(onReauth);
    await connect(DOC_A);
    await ask();

    send(hello(DOC_B)); // a new document replaces the asker
    await settle();
    expect(signal.aborted).toBe(true);

    finish({ state: "done", token: TOKEN });
    await settle();
    await vi.advanceTimersByTimeAsync(301_000);
    expect(answers()).toEqual([]);
  });

  it("sends nothing when the frame loads again while the prompt runs", async () => {
    let finish;
    start(
      vi.fn(
        () =>
          new Promise((resolve) => {
            finish = resolve;
          }),
      ),
    );
    await connect();
    await ask();

    bridge.documentLoaded();
    finish({ state: "done", token: TOKEN });
    await settle();
    await vi.advanceTimersByTimeAsync(301_000);
    expect(answers()).toEqual([]);
  });

  it("sends nothing after dispose", async () => {
    let finish;
    start(
      vi.fn(
        () =>
          new Promise((resolve) => {
            finish = resolve;
          }),
      ),
    );
    await connect();
    await ask();
    bridge.dispose();
    finish({ state: "done", token: TOKEN });
    await settle();
    expect(answers()).toEqual([]);
  });

  it("reports only {kind, state} for each answer, never the token, doc or request", async () => {
    start(vi.fn(async () => ({ state: "done", token: TOKEN })));
    await connect();
    await ask();

    const reported = events.filter((event) => event.kind === "reauth");
    expect(reported).toEqual([{ kind: "reauth", state: "done" }]);
    expect(JSON.stringify(events)).not.toContain(TOKEN);
    expect(JSON.stringify(events)).not.toContain(REQ_1);
  });
});
