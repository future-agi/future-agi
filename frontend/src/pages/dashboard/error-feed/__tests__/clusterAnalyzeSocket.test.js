import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import {
  ACCOUNT_SWITCHED_CLOSE_CODE,
  ACCOUNT_SWITCHED_CLOSE_REASON,
  ACCOUNT_SWITCHED_MESSAGE,
} from "src/components/websocket/socket-auth";
import { createConversation } from "src/sections/falcon-ai/hooks/useFalconAPI";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";
import {
  hydrateFromCache,
  hydrateTrailFromCache,
  prewarmSocket,
  runFollowUp,
  startRun,
} from "../clusterAnalyzeSocket";
import { MESSAGE_TYPE, RUN_STATE, STREAM_STATUS } from "../constants";
import { useErrorFeedStore } from "../store";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/config-global", () => ({
  HOST_API: "http://api.example.test/",
  CURRENT_ENVIRONMENT: "local",
}));
vi.mock("src/sections/falcon-ai/hooks/useFalconAPI", () => ({
  createConversation: vi.fn(),
}));

const stubTicketFetch = () => {
  let seq = 0;
  const fetchMock = vi.fn(async () => {
    seq += 1;
    const ticket = `t${String(seq).padStart(42, "0")}`;
    return { ok: true, status: 200, json: async () => ({ ticket }) };
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
};

// The signed-in tab knows its account, so its sockets open at once.
beforeEach(() => sessionStorage.setItem(SS_KEY_USER_ID, "u1"));
afterEach(() => {
  vi.unstubAllGlobals();
  sessionStorage.clear();
});

it("prewarms the Falcon handshake in the selected workspace", async () => {
  const socket = vi.fn(function () {});
  const fetchMock = stubTicketFetch();
  vi.stubGlobal("WebSocket", socket);

  prewarmSocket({ token: "padded==", workspaceId: "ws/1" });
  await vi.waitFor(() => {
    expect(fetchMock).toHaveBeenCalledWith(
      "http://api.example.test/accounts/handoff/ws-ticket/",
      expect.objectContaining({
        method: "POST",
        headers: expect.objectContaining({ Authorization: "Bearer padded==" }),
        body: JSON.stringify({
          path: "/ws/falcon-ai/",
          query: { workspace_id: "ws/1" },
        }),
      }),
    );
    expect(socket).toHaveBeenCalledWith(
      expect.stringMatching(
        /^ws:\/\/api\.example\.test\/ws\/falcon-ai\/\?ticket=[A-Za-z0-9_-]{43}$/,
      ),
    );
  });
});

describe("a run the server cancels", () => {
  const sockets = [];
  // Opens on its own once the engine has attached its handlers.
  class Socket {
    static CONNECTING = 0;
    static OPEN = 1;
    static CLOSING = 2;
    static CLOSED = 3;
    constructor() {
      this.readyState = Socket.CONNECTING;
      this.sent = [];
      sockets.push(this);
      Promise.resolve().then(() => {
        this.readyState = Socket.OPEN;
        this.onopen?.();
      });
    }
    send(frame) {
      this.sent.push(JSON.parse(frame));
    }
    close() {
      this.readyState = Socket.CLOSED;
    }
    receive(frame) {
      this.onmessage?.({ data: JSON.stringify(frame) });
    }
  }
  const run = { clusterId: "E-1", projectId: "p-1", token: "tok" };
  const thread = () =>
    useErrorFeedStore.getState().analyzeThreadsByCluster[run.clusterId];

  const connect = () => {
    vi.useFakeTimers();
    stubTicketFetch();
    vi.stubGlobal("WebSocket", Socket);
    useErrorFeedStore.setState({ analyzeThreadsByCluster: {} });
  };

  afterEach(() => {
    // The server drops the socket, so the next test opens its own.
    for (const socket of sockets.splice(0)) {
      socket.readyState = Socket.CLOSED;
      socket.onclose?.();
    }
    vi.useRealTimers();
  });

  it("ends the analysis and says it was cancelled", async () => {
    connect();
    createConversation.mockResolvedValue({ result: { id: "conv-run" } });

    await startRun(run);

    const [socket] = sockets;
    expect(socket.sent).toEqual([
      expect.objectContaining({ type: "chat", conversation_id: "conv-run" }),
    ]);
    socket.receive({
      type: "rca_step_start",
      data: { conversation_id: "conv-run", call_id: "c1", tool: "list" },
    });
    expect(thread().runState).toBe(RUN_STATE.STREAMING);

    socket.receive({
      type: "cancelled",
      data: { conversation_id: "conv-run" },
    });

    const ended = thread();
    expect(ended.runState).toBe(RUN_STATE.DONE);
    expect(ended.messages.at(-1)).toMatchObject({
      type: MESSAGE_TYPE.SYNTHESIS,
      headline:
        "The analysis was cancelled before it finished. Hit Re-run to try again.",
      category: "error",
    });
    // The run is over: a later frame for it changes nothing.
    socket.receive({
      type: "rca_reasoning",
      data: { conversation_id: "conv-run", reasoning: "Later text." },
    });
    expect(thread()).toBe(ended);
  });

  it.each([
    ["", "The answer was cancelled before it finished. Ask again."],
    ["Part of the answer.", "Part of the answer."],
  ])(
    "ends a follow-up answer that had streamed %j",
    async (streamed, shown) => {
      connect();
      useErrorFeedStore.getState().setAnalyzeThread(run.clusterId, {
        messages: [],
        runState: RUN_STATE.DONE,
        startedAt: null,
        conversationId: "conv-follow-up",
      });

      await runFollowUp({ ...run, question: "Why did it fail?" });

      const [socket] = sockets;
      const data = { conversation_id: "conv-follow-up" };
      socket.receive({
        type: "tool_call_start",
        data: { ...data, call_id: "tc_1", tool_name: "synthetic_tool" },
      });
      if (streamed) {
        socket.receive({
          type: "text_delta",
          data: { ...data, delta: streamed },
        });
      }
      expect(thread().followUpRunState).toBe(RUN_STATE.STREAMING);

      socket.receive({ type: "cancelled", data });

      expect(thread().followUpRunState).toBe(RUN_STATE.DONE);
      expect(
        thread().messages.find((m) => m.type === MESSAGE_TYPE.SUBAGENT),
      ).toMatchObject({ status: STREAM_STATUS.DONE, answer: shown });
    },
  );

  it("lazily creates a conversation with cached synthesis context for follow-ups", async () => {
    connect();
    createConversation.mockResolvedValue({ result: { id: "conv-cached-fu" } });
    hydrateFromCache({
      clusterId: run.clusterId,
      rca: {
        synthesis: "The retry loop drops the auth header.",
        fix: "Preserve Authorization across retries.",
        confidence: "H",
      },
    });

    await runFollowUp({ ...run, question: "Which traces show this?" });

    expect(createConversation).toHaveBeenCalledWith(
      `Cluster ${run.clusterId} analysis`,
      "error-feed",
      { hidden: true },
    );
    expect(thread().conversationId).toBe("conv-cached-fu");
    expect(thread().cachedOnly).toBe(false);

    const [socket] = sockets;
    expect(socket.sent).toHaveLength(1);
    expect(socket.sent[0]).toMatchObject({
      type: "chat",
      conversation_id: "conv-cached-fu",
    });
    expect(socket.sent[0].message).toContain(
      "The retry loop drops the auth header.",
    );
    expect(socket.sent[0].message).toContain(
      "Preserve Authorization across retries.",
    );
    expect(socket.sent[0].message).toContain("Which traces show this?");

    // Complete first follow-up and verify a second reuses the same conversation.
    socket.receive({
      type: "text_delta",
      data: { conversation_id: "conv-cached-fu", delta: "Trace t-1." },
    });
    socket.receive({
      type: "done",
      data: { conversation_id: "conv-cached-fu" },
    });

    createConversation.mockClear();
    await runFollowUp({ ...run, question: "Any other endpoints?" });
    expect(createConversation).not.toHaveBeenCalled();
    expect(socket.sent[1]).toMatchObject({
      type: "chat",
      conversation_id: "conv-cached-fu",
      message: "Any other endpoints?",
    });
  });

  it("surfaces an error cleanly when follow-up conversation creation fails", async () => {
    connect();
    createConversation.mockRejectedValue(new Error("boom"));
    hydrateFromCache({
      clusterId: run.clusterId,
      rca: {
        synthesis: "The retry loop drops the auth header.",
        fix: "Preserve Authorization across retries.",
        confidence: "H",
      },
    });

    await runFollowUp({ ...run, question: "Which traces show this?" });

    expect(thread().followUpRunState).toBe(RUN_STATE.DONE);
    expect(
      thread().messages.find((m) => m.type === MESSAGE_TYPE.SUBAGENT),
    ).toMatchObject({
      status: STREAM_STATUS.DONE,
      answer: "Couldn't start a follow-up conversation. Please ask again.",
    });
  });
});

describe("lazy rca_trace hydration", () => {
  beforeEach(() => {
    useErrorFeedStore.setState({ analyzeThreadsByCluster: {} });
  });

  it("seeds synthesis-only from core detail and upgrades when lazy trail arrives", () => {
    const rca = {
      synthesis: "The agent drops the tool call.",
      fix: "Require the lookup step.",
      confidence: "H",
      analyzed_at: "2026-12-20T10:00:00Z",
    };

    hydrateFromCache({ clusterId: "E-LAZY", rca });
    const initial =
      useErrorFeedStore.getState().analyzeThreadsByCluster["E-LAZY"];
    expect(initial.cachedOnly).toBe(true);
    expect(initial.trailHydrated).toBe(false);
    expect(initial.messages).toHaveLength(1);
    expect(initial.messages[0].type).toBe(MESSAGE_TYPE.SYNTHESIS);

    hydrateTrailFromCache({
      clusterId: "E-LAZY",
      rca,
      trace: [
        { type: "reasoning", text: "Inspected failing spans." },
        {
          type: "synthesis",
          synthesis: rca.synthesis,
          fix: rca.fix,
          confidence: "H",
        },
      ],
    });

    const upgraded =
      useErrorFeedStore.getState().analyzeThreadsByCluster["E-LAZY"];
    expect(upgraded.trailHydrated).toBe(true);
    expect(upgraded.messages.map((m) => m.type)).toEqual([
      MESSAGE_TYPE.REASONING,
      MESSAGE_TYPE.SYNTHESIS,
    ]);
  });

  it("does not overwrite a live or follow-up thread when lazy trail arrives", () => {
    useErrorFeedStore.getState().setAnalyzeThread("E-LIVE", {
      conversationId: "conv-live",
      runState: RUN_STATE.STREAMING,
      cachedOnly: false,
      startedAt: Date.now(),
      messages: [{ id: "m1", type: MESSAGE_TYPE.REASONING, text: "Live" }],
    });

    hydrateTrailFromCache({
      clusterId: "E-LIVE",
      rca: { synthesis: "Cached" },
      trace: [{ type: "reasoning", text: "Stale cached trail" }],
    });

    const live = useErrorFeedStore.getState().analyzeThreadsByCluster["E-LIVE"];
    expect(live.conversationId).toBe("conv-live");
    expect(live.messages).toEqual([
      { id: "m1", type: MESSAGE_TYPE.REASONING, text: "Live" },
    ]);
  });

  it("does not overwrite a cached thread once a follow-up has started", () => {
    hydrateFromCache({
      clusterId: "E-CACHED-FU",
      rca: { synthesis: "Cached synthesis." },
    });
    const before =
      useErrorFeedStore.getState().analyzeThreadsByCluster["E-CACHED-FU"];
    useErrorFeedStore.getState().setAnalyzeThread("E-CACHED-FU", {
      ...before,
      followUpRunState: RUN_STATE.STREAMING,
      messages: [
        ...before.messages,
        { id: "fu-1-u", type: MESSAGE_TYPE.USER_QUESTION, text: "Why?" },
      ],
    });

    hydrateTrailFromCache({
      clusterId: "E-CACHED-FU",
      rca: { synthesis: "Cached synthesis." },
      trace: [{ type: "reasoning", text: "Late trail" }],
    });

    const after =
      useErrorFeedStore.getState().analyzeThreadsByCluster["E-CACHED-FU"];
    expect(after.trailHydrated).toBe(false);
    expect(after.messages.map((m) => m.type)).toEqual([
      MESSAGE_TYPE.SYNTHESIS,
      MESSAGE_TYPE.USER_QUESTION,
    ]);
  });

  it("emits a SUGGESTIONS message when the replayed synthesis frame carries suggested_questions", () => {
    const rca = {
      synthesis: "Prompt omits guard.",
      fix: "Add guard.",
      confidence: "H",
    };
    hydrateFromCache({ clusterId: "E-SUG", rca });
    hydrateTrailFromCache({
      clusterId: "E-SUG",
      rca,
      trace: [
        { type: "reasoning", text: "Checked failing turns." },
        {
          type: "synthesis",
          synthesis: rca.synthesis,
          fix: rca.fix,
          confidence: "H",
          suggested_questions: ["Q1", "Q2"],
        },
      ],
    });

    const thread =
      useErrorFeedStore.getState().analyzeThreadsByCluster["E-SUG"];
    expect(thread.messages.at(-1)).toEqual({
      id: "h-sug-E-SUG",
      type: MESSAGE_TYPE.SUGGESTIONS,
      items: ["Q1", "Q2"],
    });
  });

  it("omits SUGGESTIONS when the replayed synthesis frame has no suggested_questions", () => {
    const rca = {
      synthesis: "Prompt omits guard.",
      fix: "Add guard.",
      confidence: "H",
    };
    hydrateFromCache({ clusterId: "E-NOSUG", rca });
    hydrateTrailFromCache({
      clusterId: "E-NOSUG",
      rca,
      trace: [
        {
          type: "synthesis",
          synthesis: rca.synthesis,
          fix: rca.fix,
          confidence: "H",
        },
      ],
    });

    const thread =
      useErrorFeedStore.getState().analyzeThreadsByCluster["E-NOSUG"];
    expect(
      thread.messages.some((m) => m.type === MESSAGE_TYPE.SUGGESTIONS),
    ).toBe(false);
  });
});

describe("account-switched 4001 close", () => {
  it("shows the reload message on a 4001 account_switched close and stays silent on plain 4001", async () => {
    vi.mocked(enqueueSnackbar).mockClear();
    const opened = [];
    class Socket {
      static CONNECTING = 0;
      static OPEN = 1;
      static CLOSING = 2;
      static CLOSED = 3;
      constructor() {
        this.readyState = Socket.OPEN;
        opened.push(this);
        Promise.resolve().then(() => this.onopen?.());
      }
      send() {}
      close() {
        this.readyState = Socket.CLOSED;
      }
    }
    stubTicketFetch();
    vi.stubGlobal("WebSocket", Socket);

    prewarmSocket({ token: "tok", workspaceId: "ws-1" });
    await vi.waitFor(() => expect(opened).toHaveLength(1));

    opened[0].onclose?.({
      code: ACCOUNT_SWITCHED_CLOSE_CODE,
      reason: ACCOUNT_SWITCHED_CLOSE_REASON,
    });

    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(ACCOUNT_SWITCHED_MESSAGE, {
      variant: "error",
      key: ACCOUNT_SWITCHED_CLOSE_REASON,
      preventDuplicate: true,
    });

    vi.mocked(enqueueSnackbar).mockClear();
    prewarmSocket({ token: "tok", workspaceId: "ws-1" });
    await vi.waitFor(() => expect(opened).toHaveLength(2));

    opened[1].onclose?.({ code: 4001 });
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });
});

describe("the answer to a follow-up question", () => {
  const sockets = [];
  class Socket {
    static CONNECTING = 0;

    static OPEN = 1;

    readyState = 1;

    constructor() {
      sockets.push(this);
      queueMicrotask(() => this.onopen?.());
    }

    send() {}

    close() {
      this.readyState = 3;
      this.onclose?.({ code: 1000 });
    }
  }
  const clusterId = "cluster-restart";
  const thread = () =>
    useErrorFeedStore.getState().analyzeThreadsByCluster[clusterId];
  const card = () =>
    thread().messages.find((m) => m.type === MESSAGE_TYPE.SUBAGENT);
  const frame = (type, data) =>
    sockets.at(-1).onmessage({
      data: JSON.stringify({ type, data: { conversation_id: "c9", ...data } }),
    });

  beforeEach(async () => {
    stubTicketFetch();
    vi.stubGlobal("WebSocket", Socket);
    useErrorFeedStore.getState().setAnalyzeThread(clusterId, {
      messages: [],
      runState: RUN_STATE.DONE,
      conversationId: "c9",
    });
    // A connection of this test, whatever an earlier one left open.
    await runFollowUp({ clusterId, question: "Why?", token: "t" });
  });
  afterEach(() => sockets.splice(0).forEach((socket) => socket.close()));

  it("takes back the start of an answer that the model began anew", () => {
    frame("text_delta", { delta: "Looking. " });
    frame("text_delta", { delta: "The cause is a tim" });
    frame("reply_restarted", { content: "Looking. " });
    expect(card().answer).toBe("Looking. ");
    frame("text_delta", { delta: "The cause is a timeout." });
    expect(card().answer).toBe("Looking. The cause is a timeout.");
  });

  it.each(["error", "message"])("shows an error that comes as %s", (field) => {
    frame("error", { [field]: "The AI model is busy right now." });
    expect(card().answer).toBe("The AI model is busy right now.");
    expect(card().error).toBeNull();
    expect(thread().followUpRunState).toBe(RUN_STATE.DONE);
  });

  it("is not ended by the turn before it", async () => {
    const turns = [];
    sockets.at(-1).send = (raw) => turns.push(JSON.parse(raw).turn_id);
    frame("error", { error: "The AI model is busy right now." });
    await runFollowUp({ clusterId, question: "And now?", token: "t" });
    expect(turns).toEqual([expect.any(String)]);
    frame("done", { turn_id: "turn-before" });
    expect(thread().followUpRunState).toBe(RUN_STATE.STREAMING);
    frame("text_delta", { turn_id: turns[0], delta: "Second." });
    frame("done", { turn_id: turns[0] });
    expect(thread().messages.at(-1)).toMatchObject({
      answer: "Second.",
      status: STREAM_STATUS.DONE,
    });
  });

  // The fragment stood there as the finished answer.
  it.each([
    [
      "an error",
      () => frame("error", { error: "The connection failed." }),
      "The connection failed.",
    ],
    [
      "a cancelled run",
      () => frame("cancelled", {}),
      "The answer was cancelled before it finished. Ask again.",
    ],
    [
      "a lost connection",
      () => sockets.at(-1).close(),
      "The connection dropped before the answer was finished. Ask again.",
    ],
  ])("keeps the text and says beside it that %s ended it", (_, end, why) => {
    frame("text_delta", { delta: "The charge will be" });
    end();
    expect(card()).toMatchObject({
      answer: "The charge will be",
      error: why,
      status: STREAM_STATUS.DONE,
    });
    expect(thread().followUpRunState).toBe(RUN_STATE.DONE);
  });
});
