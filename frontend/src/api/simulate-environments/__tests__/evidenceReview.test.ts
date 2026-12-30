import type { ReactNode } from "react";
import { createElement } from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  auth: {
    user: { id: "u1", accessToken: "tok-1==", organization: { id: "org-1" } },
    authenticated: true,
  },
  axiosGet: vi.fn(),
}));

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => mocks.auth,
}));

vi.mock("src/config-global", () => ({
  HOST_API: "https://api.example.test",
  CURRENT_ENVIRONMENT: "local",
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal<typeof import("src/utils/axios")>();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: mocks.axiosGet,
    },
  };
});

import { parseSessionObserveListResponse } from "src/api/project/observe-contracts";
import { __resetEpochSocketForTests } from "src/hooks/useEpochSocket";
import {
  REVIEW_POLL_MS,
  reviewMoving,
  toObserveRow,
  useEvidenceReview,
  type EvidenceReview,
} from "../evidenceReview";

// One row of the Observe session list (list_sessions) as the picker reads it.
// When a message could not be read in full the row lists its side under
// `content_unavailable`, and that message holds only the stored, shortened
// preview (tracer/views/trace_session.py).
const SESSION_ID = "6f1d2c3b-4a5e-4f70-8b9c-0d1e2f3a4b5c";
const PREVIEW = "Where is my refund? I ordered it on the";

const sessionRow = (overrides: Record<string, unknown> = {}) => ({
  session_id: SESSION_ID,
  session_name: null,
  first_message: "Where is my\n  refund?",
  start_time: "2026-11-29T10:00:00Z",
  duration: 42,
  total_traces_count: 3,
  ...overrides,
});

const previewRow = (overrides: Record<string, unknown> = {}) =>
  sessionRow({
    first_message: PREVIEW,
    content_unavailable: ["first_message"],
    ...overrides,
  });

describe("toObserveRow titles a session", () => {
  it("with its first message on one line", () => {
    expect(toObserveRow("session", sessionRow())).toEqual({
      id: SESSION_ID,
      title: "Where is my refund?",
      startedAt: "2026-11-29T10:00:00Z",
      durationMs: 42000,
      traces: 3,
      failed: false,
    });
  });

  it("with its name when the first message is only a preview", () => {
    const row = toObserveRow(
      "session",
      previewRow({ session_name: "Refund chat" }),
    );
    expect(row.title).toBe("Refund chat");
    expect(JSON.stringify(row)).not.toContain(PREVIEW);
  });

  it.each([
    ["no name", null],
    ["an empty name", ""],
  ])(
    "with its id when the first message is only a preview and it has %s",
    (_, sessionName) => {
      const row = toObserveRow(
        "session",
        previewRow({ session_name: sessionName }),
      );
      expect(row.title).toBe(SESSION_ID);
      expect(JSON.stringify(row)).not.toContain(PREVIEW);
    },
  );

  it("with the row id when a preview has no session id or name", () => {
    const row = toObserveRow(
      "session",
      previewRow({ session_id: undefined, id: "session-row-7" }),
    );
    expect(row.title).toBe("session-row-7");
    expect(row.id).toBe("session-row-7");
  });

  it("keeps the first message when only the last message is a preview", () => {
    const row = toObserveRow(
      "session",
      sessionRow({ content_unavailable: ["last_message"] }),
    );
    expect(row.title).toBe("Where is my refund?");
  });

  it.each([
    ["absent", undefined],
    ["null", null],
    ["a string", "first_message"],
    ["an unknown side", ["bogus"]],
  ])(
    "keeps the first message when content_unavailable is %s",
    (_, contentUnavailable) => {
      const row = toObserveRow(
        "session",
        sessionRow({ content_unavailable: contentUnavailable }),
      );
      expect(row.title).toBe("Where is my refund?");
    },
  );

  it("keeps the rest of the row and leaves the source row untouched", () => {
    const source = previewRow({ session_name: "Refund chat" });
    const before = previewRow({ session_name: "Refund chat" });
    expect(toObserveRow("session", source)).toEqual({
      id: SESSION_ID,
      title: "Refund chat",
      startedAt: "2026-11-29T10:00:00Z",
      durationMs: 42000,
      traces: 3,
      failed: false,
    });
    expect(source).toEqual(before);
  });

  it("keeps the marker through the generated session-list parse", () => {
    const result = parseSessionObserveListResponse({
      status: true,
      result: {
        metadata: { total_rows: 1 },
        table: [previewRow()],
        config: [],
      },
    });
    const rows = result.table.map((row: Record<string, unknown>) =>
      toObserveRow("session", row),
    );
    expect(rows.map((row: { title: string }) => row.title)).toEqual([
      SESSION_ID,
    ]);
    expect(JSON.stringify(rows)).not.toContain(PREVIEW);
  });
});

describe("toObserveRow titles traces and calls as before", () => {
  it("a trace by its name, whatever content is unavailable", () => {
    const row = toObserveRow("trace", {
      trace_id: "trace-1",
      trace_name: "checkout",
      content_unavailable: ["input", "output"],
    });
    expect(row.title).toBe("checkout");
  });

  it("a call by the caller's number, else the customer's name", () => {
    const byNumber = toObserveRow("call", {
      trace_id: "call-1",
      phone_number: "+15550100",
    });
    const byName = toObserveRow("call", {
      trace_id: "call-2",
      customer_name: "Ada",
    });
    expect([byNumber.title, byName.title]).toEqual(["+15550100", "Ada"]);
  });
});

class FakeWebSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;
  static instances: FakeWebSocket[] = [];

  readyState = FakeWebSocket.CONNECTING;
  onopen: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;
  onclose: ((ev: CloseEvent) => void) | null = null;

  constructor() {
    FakeWebSocket.instances.push(this);
  }

  send() {}

  close() {
    this.readyState = FakeWebSocket.CLOSED;
  }

  open() {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.(new Event("open"));
  }
}

function makeReview(overrides: Partial<EvidenceReview> = {}): EvidenceReview {
  return {
    id: "imp-1",
    source_kind: "session",
    source_name: "Support",
    project_id: "proj-1",
    dataset_id: null,
    created_at: "2026-12-01T10:00:00Z",
    production: true,
    simulated: false,
    drafting: false,
    reproducing: false,
    goal: "reproduce",
    starting_data: "synthetic",
    suite: "",
    tags: [],
    progress: {
      total: 4,
      pending: 0,
      queued: 0,
      drafting: 0,
      drafted: 4,
      blocked: 0,
      added: 0,
      rejected: 0,
      merged: 0,
      batches_done: 1,
      batches_total: 1,
      batch_size: 20,
      stopped: false,
      stopped_reason: null,
      stopped_message: "",
    },
    epoch_blocker: null,
    epoch_defaults: null as unknown as EvidenceReview["epoch_defaults"],
    epoch: null,
    cases: [],
    ...overrides,
  };
}

describe("reviewMoving and useEvidenceReview safety polling", () => {
  let originalWebSocket: typeof globalThis.WebSocket;

  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    originalWebSocket = globalThis.WebSocket;
    globalThis.WebSocket = FakeWebSocket as unknown as typeof WebSocket;
    FakeWebSocket.instances = [];
    sessionStorage.clear();
    sessionStorage.setItem("currentUserId", "u1");
    sessionStorage.setItem("workspaceId", "ws-1");
    mocks.axiosGet.mockReset();
  });

  afterEach(() => {
    __resetEpochSocketForTests();
    globalThis.WebSocket = originalWebSocket;
    vi.useRealTimers();
    sessionStorage.clear();
  });

  it("treats drafting=true as active even if queued/drafting counts are zero", () => {
    expect(reviewMoving(makeReview({ drafting: true }))).toBe(true);
    expect(reviewMoving(makeReview({ drafting: false }))).toBe(false);
    expect(reviewMoving(makeReview({ reproducing: true }))).toBe(true);
  });

  it("keeps polling past 82s while drafting=true even with WebSocket connected, and stops once drafting completes or drawer closes", async () => {
    const draftingData = makeReview({
      drafting: true,
      progress: {
        ...makeReview().progress,
        queued: 2,
        drafting: 1,
        drafted: 1,
      },
    });
    const completedData = makeReview({ drafting: false });
    mocks.axiosGet.mockResolvedValue({ data: draftingData });

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client }, children);

    const { result, rerender, unmount } = renderHook(
      ({ open }: { open: boolean }) =>
        useEvidenceReview("env-1", "imp-1", { enabled: open }),
      { wrapper, initialProps: { open: true } },
    );

    await waitFor(() => expect(mocks.axiosGet).toHaveBeenCalledTimes(1));

    // Connect WebSocket: safety poll must still fire every REVIEW_POLL_MS (10s)
    // while drafting is true (past the old ~82s stall).
    act(() => {
      FakeWebSocket.instances[0].open();
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(REVIEW_POLL_MS * 9 + 500);
    });
    const callsWhileDrafting = mocks.axiosGet.mock.calls.length;
    expect(callsWhileDrafting).toBeGreaterThanOrEqual(8);

    // Transition to terminal drafting=false: polling must stop completely.
    mocks.axiosGet.mockResolvedValue({ data: completedData });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(REVIEW_POLL_MS + 500);
    });
    await waitFor(() => expect(result.current.data?.drafting).toBe(false));

    const callsAtDone = mocks.axiosGet.mock.calls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(REVIEW_POLL_MS * 4);
    });
    expect(mocks.axiosGet).toHaveBeenCalledTimes(callsAtDone);

    // Closing the drawer (enabled=false) also stops polling even if drafting resumes.
    mocks.axiosGet.mockResolvedValue({ data: draftingData });
    rerender({ open: false });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(REVIEW_POLL_MS * 3);
    });
    expect(mocks.axiosGet).toHaveBeenCalledTimes(callsAtDone);

    unmount();
  });
});
