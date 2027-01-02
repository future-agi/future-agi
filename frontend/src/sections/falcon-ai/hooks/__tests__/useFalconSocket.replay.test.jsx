// Back in a chat whose answer this very tab is receiving. The run writes to the
// same socket, so its new frames come before the replay that was asked for, and
// in the middle of it. The page showed the answer from the middle on.
import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fixture,
  flush,
  sockets,
} from "src/components/websocket/socket-recovery-fixture";
import { getConversation } from "../useFalconAPI";
import { useFalconSocket } from "../useFalconSocket";

const X = "chat-x";
const question = { id: "q1", role: "user", content: "Write" };
const words = (from, to) =>
  Array.from({ length: to - from + 1 }, (_, n) => `w${from + n} `).join("");

let store;
let hook;
let frame;
let word;
let turnId;

// The tab asks, sees the first ten words, opens another chat and comes back.
const comeBack = () => {
  act(() => {
    store.setCurrentConversation(X);
    store.setMessages([question], null);
    store.setStreaming(true, null);
    hook.result.current.sendReconnect(X);
  });
};
const replay = (from, to, more) => {
  for (let n = from; n <= to; n += 1) word(n, more);
};
const status = (event_count, name = "running", more) =>
  frame("reconnect_status", { status: name, event_count, ...more });
const reply = () =>
  store.getState().messages.find((m) => m.role === "assistant");

beforeEach(async () => {
  const { createFalconStore } = await vi.importActual(
    "../../store/useFalconStore",
  );
  const own = createFalconStore();
  store = { getState: own.getState, subscribe: own.subscribe };
  [
    "setCurrentConversation",
    "setMessages",
    "setStreaming",
    "addMessage",
  ].forEach((name) => {
    store[name] = (...args) => own.getState()[name](...args);
  });
  fixture.store.currentConversationId = null;
  vi.mocked(getConversation).mockReset();
  vi.mocked(getConversation).mockResolvedValue({
    result: {
      messages: [
        question,
        { id: "r1", role: "assistant", content: "As saved.", stopped: true },
      ],
    },
  });
  hook = renderHook(() => useFalconSocket({ store: own }));
  await flush();
  const ws = sockets.at(-1);
  ws.readyState = WebSocket.OPEN;
  frame = (type, data, seq) =>
    act(() =>
      ws.onmessage({
        data: JSON.stringify({
          type,
          seq,
          data: { conversation_id: X, ...data },
        }),
      }),
    );
  word = (n, more) =>
    frame("text_delta", { message_id: "r1", delta: `w${n} `, ...more }, n);
  const send = vi.spyOn(ws, "send");
  turnId = () =>
    send.mock.calls.map(([raw]) => JSON.parse(raw)).find((f) => f.turn_id)
      .turn_id;

  act(() => {
    store.setCurrentConversation(X);
    store.addMessage(question);
    store.addMessage({ id: "assistant-1", role: "assistant", content: "" });
    store.setStreaming(true, "assistant-1");
    hook.result.current.sendChat("Write", X, {}, []);
  });
  replay(1, 10);
  act(() => store.setCurrentConversation("other"));
  word(11);
});

describe("a replay on the socket that also carries the run", () => {
  it("shows the answer from its first word", () => {
    comeBack();
    replay(12, 14); // live, before the server has read the request
    expect(reply()).toBeUndefined();
    status(13);
    replay(1, 6);
    word(15); // live, in the middle of the replay
    replay(7, 13);
    replay(16, 17);
    expect(reply().content).toBe(words(1, 17));
  });

  it("shows it while the replay comes, and each word once", () => {
    comeBack();
    status(11);
    replay(1, 3);
    expect(reply().content).toBe(words(1, 3));
    replay(4, 11);
    word(11);
    word(12);
    expect(reply().content).toBe(words(1, 12));
  });

  it("takes what the server saved when the answer is stopped", async () => {
    comeBack();
    status(11);
    replay(1, 11);
    frame("stopped", {});
    expect(reply().stopped).toBe(true);
    await flush();
    await flush();
    expect(getConversation).toHaveBeenCalledWith(X);
    expect(reply()).toMatchObject({ content: "As saved.", stopped: true });
    expect(store.getState().isStreaming).toBe(false);
  });

  it.each(["done", "stopped"])(
    "does not stay locked when %s comes before the replay",
    async (type) => {
      comeBack();
      word(12);
      frame(type, { message_id: "r1" }, type === "done" ? 13 : undefined);
      await flush();
      await flush();
      expect(store.getState().isStreaming).toBe(false);
      expect(reply().content).toBe("As saved.");
      // The replay comes all the same, and changes nothing.
      status(13, "done");
      replay(1, 12);
      expect(reply().content).toBe("As saved.");
    },
  );

  // The server reads how the run stands, then the live end overtakes its answer.
  it.each([
    ["done", "running", 13],
    ["done", "running", 12],
    ["stopped", "running", 12],
    ["stopped", "cancelled", 12],
  ])(
    "is over with %s, though the answer then says %s",
    async (end, name, count) => {
      comeBack();
      word(12);
      frame(end, { message_id: "r1" }, end === "done" ? 13 : undefined);
      await flush();
      await flush();
      status(count, name);
      replay(1, 12);
      if (count === 13) frame("done", { message_id: "r1" }, 13);
      if (name === "cancelled") frame("stopped", {});
      await flush();
      await flush();
      expect(store.getState().isStreaming).toBe(false);
      expect(reply().content).toBe("As saved.");
      // The next question is answered as ever.
      act(() => {
        store.addMessage({ id: "assistant-2", role: "assistant", content: "" });
        store.setStreaming(true, "assistant-2");
        hook.result.current.sendChat("Again", X, {}, []);
      });
      frame("text_delta", { message_id: "r2", delta: "Two" }, 1);
      expect(store.getState().messages.at(-1).content).toBe("Two");
    },
  );

  it("is over when the last frame came before the chat was opened again", async () => {
    const turn_id = turnId();
    frame("done", { message_id: "r1", turn_id }, 12); // while "other" is open
    comeBack();
    status(12, "running", { turn_id }); // not written down as done yet
    replay(1, 11, { turn_id });
    frame("done", { message_id: "r1", turn_id }, 12);
    await flush();
    await flush();
    expect(store.getState().isStreaming).toBe(false);
    expect(reply().content).toBe("As saved.");
  });

  it("still takes the end of a run of which the server knew nothing", async () => {
    vi.mocked(getConversation).mockResolvedValueOnce({
      result: { messages: [question] }, // not saved yet, and Redis is away
    });
    comeBack();
    status(undefined, "none");
    await flush();
    await flush();
    expect(reply()).toBeUndefined();
    word(12);
    frame("done", { message_id: "r1" }, 13);
    await flush();
    await flush();
    expect(reply().content).toBe("As saved.");
  });

  it("does not stay locked when a frame of the replay is missing", async () => {
    comeBack();
    status(13);
    replay(1, 5);
    replay(7, 12);
    frame("done", { message_id: "r1" }, 13);
    await flush();
    await flush();
    expect(reply().content).toBe("As saved.");
  });

  it("holds nothing back of an answer to the next question", () => {
    comeBack(); // and the server never answers the request
    act(() => {
      store.addMessage({ id: "assistant-2", role: "assistant", content: "" });
      store.setStreaming(true, "assistant-2");
      hook.result.current.sendChat("Again", X, {}, []);
    });
    frame("text_delta", { message_id: "r2", delta: "Two" }, 1);
    expect(reply().content).toBe("Two");
  });

  it("forgets a replay when the chat is opened again without one", () => {
    comeBack();
    act(() => {
      store.setCurrentConversation(X);
      store.setMessages([question], null);
      store.setStreaming(true, null);
    });
    word(12);
    expect(reply().content).toBe("w12 ");
  });
});
