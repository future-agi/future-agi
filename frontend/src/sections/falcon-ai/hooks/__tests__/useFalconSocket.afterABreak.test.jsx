// What the page does after its connection broke, and when frames are missing.
import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  advance,
  fixture,
  flush,
  sockets,
} from "src/components/websocket/socket-recovery-fixture";
import { getConversation } from "../useFalconAPI";
import { useFalconSocket } from "../useFalconSocket";

const X = "chat-x";
const QUESTION = { id: "q1", role: "user", content: "Write" };
const SAVED = { id: "r1", role: "assistant", content: "As saved." };

let store;
let hook;
let ws;

const frame = (type, data, seq) =>
  act(() =>
    ws.onmessage({
      data: JSON.stringify({
        type,
        ...(seq ? { seq } : {}),
        data: { conversation_id: X, ...data },
      }),
    }),
  );
const word = (seq, delta = `w${seq} `) =>
  frame("text_delta", { message_id: "r1", delta }, seq);
const status = (name, event_count, more) =>
  frame("reconnect_status", { status: name, event_count, ...more });
const state = () => store.getState();
const reply = () => state().messages.findLast((m) => m.role === "assistant");
const serverHas = (...messages) =>
  vi.mocked(getConversation).mockResolvedValue({
    result: { messages, open_confirmation: null },
  });
const settle = async () => {
  await flush();
  await flush();
};
// The frames that the page sends on a connection.
const watch = (socket) => {
  socket.sent = [];
  socket.send = (raw) => socket.sent.push(JSON.parse(raw));
};
const sent = (type) => ws.sent.filter((f) => f.type === type);
const loseConnection = () =>
  act(() => {
    ws.readyState = WebSocket.CLOSED;
    ws.onclose({ code: 1006 });
  });
const comeBack = async () => {
  await advance(1100);
  ws = sockets.at(-1);
  watch(ws);
  act(() => {
    ws.readyState = WebSocket.OPEN;
    ws.onopen();
  });
};
const ask = (text = "Write", n = 1) =>
  act(() => {
    state().addMessage({ id: `user-${n}`, role: "user", content: text });
    state().addMessage({
      id: `assistant-${n}`,
      role: "assistant",
      content: "",
    });
    state().setStreaming(true, `assistant-${n}`);
    hook.result.current.sendChat(text, X, {}, []);
  });

beforeEach(async () => {
  const { createFalconStore } = await vi.importActual(
    "../../store/useFalconStore",
  );
  const own = createFalconStore();
  store = own;
  fixture.store.currentConversationId = null;
  vi.mocked(getConversation).mockReset();
  serverHas(QUESTION, SAVED);
  hook = renderHook(() => useFalconSocket({ store: own }));
  await flush();
  ws = sockets.at(-1);
  watch(ws);
  ws.readyState = WebSocket.OPEN;
  act(() => state().setCurrentConversation(X));
  ask();
});

describe("the saved answer after a break", () => {
  const breakAfterOneWord = async () => {
    word(1, "Completed");
    loseConnection();
    await comeBack();
  };

  it("takes the place of a text whose rest the server no longer replays", async () => {
    serverHas(QUESTION, { ...SAVED, content: "Completed answer." });
    await breakAfterOneWord();
    status("none");
    await settle();
    expect(state().isStreaming).toBe(false);
    expect(reply().content).toBe("Completed answer.");
  });

  it.each(["done", "stopped"])(
    "takes the place of the text after %s",
    async (end) => {
      await breakAfterOneWord();
      status("running", 1);
      word(2);
      frame(end, { message_id: "r1" }, end === "done" ? 3 : undefined);
      await settle();
      expect(reply().content).toBe("As saved.");
      expect(Boolean(reply().stopped)).toBe(false);
      expect(state().messages).toHaveLength(2);
    },
  );

  it("leaves the text when the server has no answer to the question", async () => {
    serverHas(QUESTION);
    await breakAfterOneWord();
    status("none");
    await settle();
    expect(state().messages.map((m) => [m.role, m.content])).toEqual([
      ["user", "Write"],
      ["assistant", "Completed"],
    ]);
  });

  it("leaves a question that never reached the server", async () => {
    word(1, "First");
    frame("done", { message_id: "r1" }, 2);
    ask("Second", 2);
    serverHas(QUESTION, { ...SAVED, content: "First" });
    loseConnection();
    await comeBack();
    status("none");
    await settle();
    expect(state().isStreaming).toBe(false);
    expect(state().messages.map((m) => m.content)).toEqual([
      "Write",
      "First",
      "Second",
      "",
    ]);
  });

  it("keeps a message that still waits for the connection", async () => {
    await breakAfterOneWord();
    status("none");
    loseConnection();
    act(() => {
      state().addMessage({ id: "user-2", role: "user", content: "And then?" });
      state().addMessage({ id: "assistant-2", role: "assistant", content: "" });
      state().setStreaming(true, "assistant-2");
      hook.result.current.sendChat("And then?", X, {}, []);
    });
    await settle();
    expect(state().messages.at(-2).content).toBe("And then?");
  });

  it("is asked for again when it could not be loaded", async () => {
    vi.mocked(getConversation).mockRejectedValueOnce(new Error("offline"));
    await breakAfterOneWord();
    status("none");
    await settle();
    expect(reply().content).toBe("Completed");
    loseConnection();
    await comeBack();
    await settle();
    expect(reply().content).toBe("As saved.");
  });

  it("is not loaded when nothing broke", async () => {
    word(1);
    frame("done", { message_id: "r1" }, 2);
    await settle();
    expect(getConversation).not.toHaveBeenCalled();
  });
});

describe("a run that is over when the page comes back", () => {
  const REFUSED = { ...SAVED, content: "", error: "No credit left" };

  it("frees the page after a refusal of which no frame is left", async () => {
    serverHas(QUESTION, REFUSED);
    loseConnection();
    await comeBack();
    status("error", 0);
    await settle();
    expect(state().isStreaming).toBe(false);
    expect(state().messages).toHaveLength(2);
    expect(reply().error).toBe("No credit left");
  });

  it("shows the refusal that is replayed", async () => {
    serverHas(QUESTION, REFUSED);
    loseConnection();
    await comeBack();
    status("error", 1);
    frame("error", { message_id: "r1", error: "No credit left" }, 1);
    expect(state().isStreaming).toBe(false);
    expect(reply().error).toBe("No credit left");
    await settle();
    expect(reply().error).toBe("No credit left");
  });

  it.each([
    [true, false],
    [undefined, true],
  ])(
    "calls an answer unfinished only if it is (finished: %s)",
    async (finished, isCut) => {
      serverHas(QUESTION, { ...SAVED, stopped: isCut });
      word(1, "Hello!");
      loseConnection();
      await comeBack();
      status("cancelled", 1);
      frame("stopped", { finished }, 2);
      expect(Boolean(reply().stopped)).toBe(isCut);
      await settle();
      expect(Boolean(reply().stopped)).toBe(isCut);
      expect(state().isStreaming).toBe(false);
    },
  );

  it("does not wait for a last frame that the server has lost", async () => {
    word(1);
    loseConnection();
    await comeBack();
    status("done", 2, { last_seq: 4 });
    word(2);
    expect(state().isStreaming).toBe(true);
    word(4);
    await settle();
    expect(state().isStreaming).toBe(false);
    expect(reply().content).toBe("As saved.");
  });
});

describe("a Stop without a connection", () => {
  const stop = () => act(() => hook.result.current.sendStop());
  let turnId;
  beforeEach(() => {
    turnId = sent("chat")[0].turn_id;
    expect(turnId).toMatch(/^\w+-\w+$/);
    word(1);
  });

  it("waits, says so, and goes out with the name of its turn", async () => {
    loseConnection();
    stop();
    expect(state().isStreaming).toBe(true);
    expect(reply().waiting).toMatch(/^Stopping as soon as/);
    await comeBack();
    expect(ws.sent.map((f) => f.type)).toEqual(["reconnect", "stop"]);
    expect(sent("stop")).toEqual([
      { type: "stop", conversation_id: X, turn_id: turnId },
    ]);
    status("running", 0, { turn_id: turnId });
    expect(state().isStreaming).toBe(true);
    frame("stopped", { turn_id: turnId });
    await settle();
    expect(state().isStreaming).toBe(false);
    // Once it is answered, no later connection says it again.
    loseConnection();
    await comeBack();
    expect(sent("stop")).toEqual([]);
  });

  it("is said again when the connection breaks before the answer", async () => {
    stop();
    expect(sent("stop")).toHaveLength(1);
    loseConnection();
    await comeBack();
    expect(sent("stop")).toHaveLength(1);
  });

  it("does not touch an answer that ended meanwhile", async () => {
    loseConnection();
    stop();
    await comeBack();
    status("done", 2, { turn_id: turnId });
    word(2);
    frame("done", { message_id: "r1", turn_id: turnId }, 3);
    frame("stopped", { turn_id: turnId, finished: true });
    await settle();
    expect(reply()).toMatchObject({ content: "As saved." });
    expect(reply().stopped).toBeUndefined();
  });

  it("is not forgotten when the chat is opened again meanwhile", async () => {
    loseConnection();
    stop();
    act(() => {
      state().setCurrentConversation(X);
      state().setMessages([QUESTION], null);
      state().setStreaming(true, null);
      hook.result.current.sendReconnect(X);
    });
    await comeBack();
    expect(sent("stop")).toMatchObject([{ turn_id: turnId }]);
  });

  it("is forgotten when the next question is asked", async () => {
    stop();
    ask("And then?", 2);
    loseConnection();
    await comeBack();
    expect(sent("stop")).toEqual([]);
  });

  it("reaches its chat also when another one is open by then", async () => {
    loseConnection();
    stop();
    act(() => state().setCurrentConversation("other"));
    await comeBack();
    expect(ws.sent).toEqual([
      { type: "stop", conversation_id: X, turn_id: turnId },
    ]);
  });

  it("is told to have failed when no connection comes any more", async () => {
    loseConnection();
    stop();
    await advance(1100);
    ws = sockets.at(-1);
    act(() => ws.onclose({ code: 4401 }));
    expect(state().isStreaming).toBe(false);
    expect(reply().error).toMatch(/could not be stopped/);
  });
});

describe("another turn of the same chat", () => {
  it("ends the one that the server no longer knows, and shows nothing of it", async () => {
    word(1);
    loseConnection();
    await comeBack();
    // Another tab has asked since.
    status("running", 1, { turn_id: "turn-of-another-tab" });
    frame(
      "text_delta",
      { message_id: "r2", turn_id: "turn-of-another-tab", delta: "Other" },
      1,
    );
    await settle();
    expect(state().isStreaming).toBe(false);
    expect(state().messages.map((m) => m.content)).toEqual([
      "Write",
      "As saved.",
    ]);
  });

  it("is followed when the chat is opened while it runs", () => {
    act(() => {
      state().setCurrentConversation(X);
      state().setMessages([QUESTION], null);
      state().setStreaming(true, null);
      hook.result.current.sendReconnect(X);
    });
    status("running", 1, { turn_id: "turn-of-another-tab" });
    frame(
      "text_delta",
      { message_id: "r2", turn_id: "turn-of-another-tab", delta: "Other" },
      1,
    );
    expect(reply().content).toBe("Other");
    act(() => hook.result.current.sendStop());
    expect(sent("stop").at(-1).turn_id).toBe("turn-of-another-tab");
  });
});

// The full page, the sidebar and a page that is opened again each have a connection of
// their own, and show one chat of one store.
describe("another place of Falcon on the same page", () => {
  const another = async () => {
    const other = renderHook(() => useFalconSocket({ store }));
    await flush();
    const socket = sockets.at(-1);
    watch(socket);
    return { other, socket };
  };
  const openSocket = (socket) =>
    act(() => {
      socket.readyState = WebSocket.OPEN;
      socket.onopen();
    });
  const first = async () => {
    word(1, "First");
    frame("done", { message_id: "r1" }, 2);
    await settle();
  };

  it("stops the answer that runs, not the last one it asked for itself", async () => {
    await first();
    const { other, socket } = await another();
    openSocket(socket);
    const mine = ws;
    ws = socket;
    act(() => {
      state().addMessage({ id: "user-2", role: "user", content: "Two" });
      state().addMessage({ id: "assistant-2", role: "assistant", content: "" });
      state().setStreaming(true, "assistant-2");
      other.result.current.sendChat("Two", X, {}, []);
    });
    const { turn_id } = sent("chat")[0];
    ws = mine;
    act(() => hook.result.current.sendStop());
    expect(sent("stop")).toEqual([
      { type: "stop", conversation_id: X, turn_id },
    ]);
    frame("stopped", { turn_id });
    expect(state().isStreaming).toBe(false);
  });

  it("goes on with the answer behind the last word that is shown", async () => {
    word(1);
    word(2);
    hook.unmount();
    const { socket } = await another();
    openSocket(socket);
    ws = socket;
    expect(sent("reconnect")).toMatchObject([{ last_seq: 2 }]);
    status("running", 1);
    word(3);
    expect(reply().content).toBe("w1 w2 w3 ");
  });

  it("shows each word once when both follow the answer", async () => {
    word(1);
    const mine = ws;
    const { socket } = await another();
    openSocket(socket);
    ws = socket;
    status("running", 0);
    word(2);
    ws = mine;
    word(2);
    word(3);
    ws = socket;
    word(3);
    expect(reply().content).toBe("w1 w2 w3 ");
  });
});

describe("what only this page has", () => {
  const shown = () => state().messages.map((m) => m.content);
  const q = (n, content) => ({ id: `q${n}`, role: "user", content });
  const r = (n, content) => ({ id: `r${n}`, role: "assistant", content });

  it("stays when the next question's connection breaks too", async () => {
    word(1, "First.");
    frame("done", { message_id: "r1" }, 2);
    ask("Two, which gets lost", 2);
    serverHas(q(1, "Write"), r(1, "First."));
    loseConnection();
    await comeBack();
    status("none");
    await settle();
    expect(shown()).toEqual(["Write", "First.", "Two, which gets lost", ""]);

    ask("Three", 3);
    frame("text_delta", { message_id: "r3", delta: "Third." }, 1);
    loseConnection();
    await comeBack();
    status("running", 0);
    serverHas(q(1, "Write"), r(1, "First."), q(3, "Three"), r(3, "Third."));
    frame("done", { message_id: "r3" }, 2);
    await settle();
    expect(shown()).toEqual([
      "Write",
      "First.",
      "Two, which gets lost",
      "",
      "Three",
      "Third.",
    ]);
  });

  it("keeps a question open when the typed yes got lost", async () => {
    const open_confirmation = {
      question_id: "k1",
      message_id: "r1",
      calls: [{ tool_name: "delete_dataset", text: "Delete it" }],
    };
    word(1, "Delete it?");
    frame("confirmation_question", open_confirmation, 2);
    frame("done", { message_id: "r1" }, 3);
    ask("yes", 2);
    expect(state().messages[1].confirmation.status).toBe("closed");
    vi.mocked(getConversation).mockResolvedValue({
      result: {
        messages: [q(1, "Write"), r(1, "Delete it?")],
        open_confirmation,
      },
    });
    loseConnection();
    await comeBack();
    status("none");
    await settle();
    expect(state().messages[1].confirmation.status).toBe("open");
    expect(state().messages[2].content).toBe("yes");
  });

  it("keeps the order of text and steps when nothing was missed", async () => {
    const step = { message_id: "r1", call_id: "c1", tool_name: "list" };
    word(1, "I look. ");
    loseConnection();
    await comeBack();
    status("running", 3);
    frame("tool_call_start", step, 2);
    frame("tool_call_result", { ...step, status: "completed" }, 3);
    word(4, "Two.");
    const saved = { call_id: "c1", tool_name: "list", status: "completed" };
    const blocks = () => reply().blocks.map((b) => b.type);
    serverHas(QUESTION, { ...r(1, "I look. Two."), tool_calls: [saved] });
    frame("done", { message_id: "r1" }, 5);
    await settle();
    expect(blocks()).toEqual(["text", "tool_call", "text"]);
  });
});

describe("a question whose run begins late", () => {
  it("is followed when the chat is opened again", async () => {
    const { turn_id } = sent("chat")[0];
    loseConnection();
    await comeBack();
    serverHas(QUESTION);
    // The server still reads its link, and knows only the turn before.
    status("done", 0, { turn_id: "turn-before" });
    await settle();
    expect(state().isStreaming).toBe(false);
    act(() => {
      state().setCurrentConversation(X);
      state().setMessages([QUESTION], null);
      state().setStreaming(true, null);
      hook.result.current.sendReconnect(X);
    });
    status("running", 1, { turn_id });
    frame("text_delta", { message_id: "r1", turn_id, delta: "Two" }, 1);
    expect(reply().content).toBe("Two");
  });

  it("is not ended by a late word about the turn before", async () => {
    word(1, "First");
    frame("done", { message_id: "r1" }, 2);
    ask("Two", 2);
    status("done", 0, { turn_id: "turn-before" });
    frame("text_delta", { message_id: "r2", delta: "Second" }, 1);
    expect(reply().content).toBe("Second");
    expect(state().isStreaming).toBe(true);
  });
});

describe("the numbers of the frames", () => {
  it("shows every word of the tab that asked, also two with one number", () => {
    // An older server gave the number of a word that Redis missed to the next one.
    word(3, "red ");
    word(4, "blue ");
    word(4, "green ");
    word(5, "gold");
    expect(reply().content).toBe("red blue green gold");
  });

  it("does not wait for a word of the replay that the server has lost", async () => {
    word(1);
    loseConnection();
    await comeBack();
    expect(sent("reconnect")).toMatchObject([{ last_seq: 1 }]);
    status("running", 2, { last_seq: 4 });
    word(2);
    word(4);
    word(5);
    expect(reply().content).toBe("w1 w2 w4 w5 ");
  });

  it("shows each word once when live ones overlap the replay", async () => {
    word(1);
    loseConnection();
    await comeBack();
    status("running", 2, { last_seq: 3 });
    word(2);
    word(4);
    word(3);
    word(4);
    expect(reply().content).toBe("w1 w2 w3 w4 ");
  });
});
