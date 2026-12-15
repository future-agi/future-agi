import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createConversation } from "src/sections/falcon-ai/hooks/useFalconAPI";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";
import { prewarmSocket, runFollowUp, startRun } from "../clusterAnalyzeSocket";
import { MESSAGE_TYPE, RUN_STATE, STREAM_STATUS } from "../constants";
import { useErrorFeedStore } from "../store";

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
});
