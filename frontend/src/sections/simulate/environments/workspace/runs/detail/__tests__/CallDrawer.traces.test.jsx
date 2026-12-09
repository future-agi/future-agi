/* eslint-disable react/prop-types */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import axios from "src/utils/axios";
import { handleError } from "src/utils/queryErrorHandler";
import { useLLMTracingStore } from "src/sections/projects/LLMTracing/states";

// The real call drawer, Traces panel and trace-drawer header run here; only the
// data hooks and the two heavy drawers' bodies are stood in for.
const mocks = vi.hoisted(() => ({
  traces: { projectId: null, traces: [], isError: false },
  useCallTraces: vi.fn(),
  refetch: vi.fn(),
  hasWorkers: false,
  voiceTabs: [],
}));

vi.mock("src/components/iconify", () => ({ default: () => <span /> }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("src/api/simulate-environments/runDetail", async (importOriginal) => {
  const actual = await importOriginal();
  const voiceData = { id: "voice-1", transcript: [], actors_enabled: true };
  return {
    ...actual,
    useCallDetail: () => ({ callDetail: null, isLoading: false }),
    useHasWorkers: () => mocks.hasWorkers,
    useTrialRoutes: () => ({ data: undefined }),
    // A call not read yet is pending, as the next call is while its detail loads.
    useCallExecutionV3Detail: (id) =>
      id === "voice-1"
        ? { data: voiceData, isPending: false }
        : { data: undefined, isPending: true },
    useCallTraces: mocks.useCallTraces,
  };
});

// Closes the way the product's trace drawer does: its header listens on the
// document for Escape.
vi.mock(
  "src/sections/projects/LLMTracing/LLMTracingTraceDetailDrawer",
  async () => {
    const { default: DrawerHeader } = await import(
      "src/components/traceDetail/DrawerHeader"
    );
    const { useLLMTracingStore: store } = await import(
      "src/sections/projects/LLMTracing/states"
    );
    return {
      default: function TraceDrawerStub() {
        const open = store((state) => state.traceDetailDrawerOpen);
        const setOpen = store((state) => state.setTraceDetailDrawerOpen);
        return open ? (
          <div data-testid="trace-drawer">
            <DrawerHeader
              open
              traceId={open.traceId}
              onClose={() => setOpen(null)}
            />
          </div>
        ) : null;
      },
    };
  },
);

// A Participants step asks for its trace at its own span, as the real panel's Open in trace does; the panel
// itself decides when to offer it.
vi.mock("../CallWorkersPanel", () => ({
  default: function WorkersStub({ onOpenTrace }) {
    return onOpenTrace ? (
      <button type="button" onClick={() => onOpenTrace("trace-1", "span-7")}>
        open step trace
      </button>
    ) : null;
  },
}));

vi.mock("src/components/VoiceDetailDrawerV2", async () => {
  const { useState } = await import("react");
  return {
    default: function VoiceStub({
      leftPanelTabs,
      leftPanelTab,
      onLeftPanelTabChange,
      onPrev,
      onNext,
      hasPrev,
      hasNext,
    }) {
      mocks.voiceTabs = leftPanelTabs ?? [];
      // Follows a tab its host holds, as VoiceLeftPanel does.
      const [ownTab, setOwnTab] = useState("transcript");
      const tab = leftPanelTab ?? ownTab;
      const setTab = onLeftPanelTabChange ?? setOwnTab;
      const active = (leftPanelTabs ?? []).find((t) => t.value === tab);
      return (
        <div data-testid="voice-drawer">
          <button type="button" onClick={() => setTab("transcript")}>
            transcript
          </button>
          {(leftPanelTabs ?? []).map((t) => (
            <button key={t.value} type="button" onClick={() => setTab(t.value)}>
              {t.label}
            </button>
          ))}
          <button type="button" onClick={onPrev} disabled={!hasPrev}>
            prev
          </button>
          <button type="button" onClick={onNext} disabled={!hasNext}>
            next
          </button>
          {active?.content}
        </div>
      );
    },
  };
});

const { default: CallDrawer } = await import("../CallDrawer");

const ROWS = [{ traceId: "trace-1", name: "book_ride" }];
const chatTask = {
  id: "chat-1",
  status: "completed",
  simulationCallType: "text",
};
const voiceTask = { id: "voice-1", simulationCallType: "voice" };
const URL_KEY = "traceDetailDrawerOpen";
const urlHasTrace = () =>
  new URLSearchParams(window.location.search).has(URL_KEY);

const renderChat = (props = {}, options) =>
  render(
    <CallDrawer
      task={chatTask}
      executionId="run-1"
      agentType="text"
      onClose={() => {}}
      {...props}
    />,
    options,
  );

const renderVoice = (props = {}, options) =>
  render(
    <CallDrawer
      task={voiceTask}
      executionId="run-1"
      agentType="voice"
      onClose={() => {}}
      {...props}
    />,
    options,
  );

beforeEach(() => {
  mocks.traces = { projectId: "hidden-project", traces: ROWS, isError: false };
  mocks.useCallTraces.mockImplementation(() => ({
    ...mocks.traces,
    refetch: mocks.refetch,
  }));
  mocks.hasWorkers = false;
});

afterEach(() => {
  useLLMTracingStore.getState().setTraceDetailDrawerOpen(null);
});

describe.each([
  { kind: "chat", renderDrawer: renderChat, tabRole: "tab" },
  { kind: "voice", renderDrawer: renderVoice, tabRole: "button" },
])("CallDrawer — $kind call traces", ({ renderDrawer, tabRole }) => {
  const openTraces = async (user, options) => {
    renderDrawer({}, options);
    await user.click(screen.getByRole(tabRole, { name: "Traces" }));
  };

  it("says only that there is no trace when the read returns no rows", async () => {
    mocks.traces = { projectId: null, traces: [], isError: false };
    await openTraces(userEvent.setup());

    expect(screen.getByText("No trace for this call")).toBeInTheDocument();
    expect(screen.queryByText(/code didn't send/)).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Retry" }),
    ).not.toBeInTheDocument();
  });

  it("retries the call's traces from the error state", async () => {
    const user = userEvent.setup();
    mocks.traces = { projectId: null, traces: [], isError: true };
    mocks.refetch.mockClear();
    await openTraces(user);

    expect(
      screen.getByText("Couldn't load this call's traces."),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(mocks.refetch.mock.calls).toEqual([[]]);
  });

  describe("trace requests", () => {
    const unavailable = { statusCode: 503, result: "Service unavailable" };
    let client;
    let get;

    beforeEach(async () => {
      const { useCallTraces } = await vi.importActual(
        "src/api/simulate-environments/runDetail",
      );
      mocks.useCallTraces.mockImplementation(useCallTraces);
      client = new QueryClient({
        queryCache: new QueryCache({ onError: handleError }),
        defaultOptions: { queries: { retry: false } },
      });
      get = vi.spyOn(axios, "get").mockRejectedValue(unavailable);
      enqueueSnackbar.mockClear();
    });

    afterEach(() => get.mockRestore());

    const openWithClient = (user) =>
      openTraces(user, {
        wrapper: ({ children }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      });

    const holdRows = () => {
      let finish;
      get.mockReturnValueOnce(
        new Promise((resolve) => {
          finish = resolve;
        }),
      );
      return () =>
        finish({
          data: {
            project_id: "hidden-project",
            traces: [{ trace_id: "trace-1", name: "book_ride" }],
          },
        });
    };

    it("reports retry errors inline and shows loading until rows arrive", async () => {
      const user = userEvent.setup();
      await openWithClient(user);
      await user.click(await screen.findByRole("button", { name: "Retry" }));
      await waitFor(() => {
        expect(get).toHaveBeenCalledTimes(2);
        expect(client.isFetching()).toBe(0);
        expect(
          screen.getByText("Couldn't load this call's traces."),
        ).toBeVisible();
      });
      expect(enqueueSnackbar).not.toHaveBeenCalled();

      const finish = holdRows();
      await user.click(screen.getByRole("button", { name: "Retry" }));
      expect(
        await screen.findByRole("progressbar", { name: "Loading call traces" }),
      ).toBeVisible();
      expect(
        screen.queryByText("No trace for this call"),
      ).not.toBeInTheDocument();
      await act(async () => finish());
      expect(await screen.findByText("book_ride")).toBeVisible();
    });

    it("shows loading in place of Retry while a retry after an empty result and a failed refresh reads", async () => {
      const user = userEvent.setup();
      get.mockResolvedValueOnce({ data: { project_id: null, traces: [] } });
      await openWithClient(user);
      expect(await screen.findByText("No trace for this call")).toBeVisible();
      await act(async () => {
        await client.refetchQueries({
          queryKey: ["simulation-call-traces-v3"],
        });
      });

      const finish = holdRows();
      await user.click(await screen.findByRole("button", { name: "Retry" }));
      expect(
        await screen.findByRole("progressbar", { name: "Loading call traces" }),
      ).toBeVisible();
      expect(
        screen.queryByRole("button", { name: "Retry" }),
      ).not.toBeInTheDocument();
      expect(get).toHaveBeenCalledTimes(3);
      await act(async () => finish());
      expect(await screen.findByText("book_ride")).toBeVisible();
      expect(get).toHaveBeenCalledTimes(3);
    });
  });

  it("shows cached rows without Retry when a refresh fails", async () => {
    mocks.traces.isError = true;
    await openTraces(userEvent.setup());

    expect(screen.getByText("book_ride")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Retry" }),
    ).not.toBeInTheDocument();
  });
});

describe("CallDrawer — a trace key left in the URL", () => {
  const leaveTraceInUrl = () =>
    useLLMTracingStore.getState().setTraceDetailDrawerOpen({
      traceId: "trace-1",
      projectId: "hidden-project",
    });

  it("leaves a chat call's arrows working on Transcript and clears the key", async () => {
    const user = userEvent.setup();
    const onNext = vi.fn();
    leaveTraceInUrl();
    expect(urlHasTrace()).toBe(true);

    renderChat({ hasNext: true, onNext });

    expect(urlHasTrace()).toBe(false);
    expect(useLLMTracingStore.getState().traceDetailDrawerOpen).toBeNull();
    await user.keyboard("{ArrowDown}");
    expect(onNext).toHaveBeenCalledTimes(1);
  });

  it("leaves a voice call's arrows enabled on Transcript and clears the key", () => {
    leaveTraceInUrl();

    renderVoice({ hasPrev: true, hasNext: true });

    expect(urlHasTrace()).toBe(false);
    expect(screen.getByRole("button", { name: "next" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "prev" })).toBeEnabled();
  });
});

describe("CallDrawer — a trace open over the call", () => {
  it("keeps the arrow keys from stepping a chat call, and clears the key on leaving the tab", async () => {
    const user = userEvent.setup();
    const onNext = vi.fn();
    renderChat({ hasNext: true, onNext });

    await user.click(screen.getByRole("tab", { name: "Traces" }));
    await user.click(screen.getByText("book_ride"));
    expect(urlHasTrace()).toBe(true);
    await user.keyboard("{ArrowDown}");
    expect(onNext).not.toHaveBeenCalled();

    await user.click(screen.getByRole("tab", { name: "Transcript" }));
    expect(urlHasTrace()).toBe(false);
    await user.keyboard("{ArrowDown}");
    expect(onNext).toHaveBeenCalledTimes(1);
  });

  it("turns a voice call's prev and next off", async () => {
    const user = userEvent.setup();
    renderVoice({ hasPrev: true, hasNext: true });
    expect(screen.getByRole("button", { name: "next" })).toBeEnabled();

    await user.click(screen.getByRole("button", { name: "Traces" }));
    await user.click(screen.getByText("book_ride"));

    expect(screen.getByRole("button", { name: "next" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "prev" })).toBeDisabled();
  });

  it("reads the trace with the run it was opened from", async () => {
    const user = userEvent.setup();
    renderChat();

    await user.click(screen.getByRole("tab", { name: "Traces" }));
    await user.click(screen.getByText("book_ride"));

    expect(useLLMTracingStore.getState().traceDetailDrawerOpen).toEqual({
      traceId: "trace-1",
      projectId: "hidden-project",
      testExecutionId: "run-1",
    });
  });
});

describe("CallDrawer — Escape", () => {
  it("closes the open trace and leaves the call drawer open", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    renderChat({ onClose });
    await user.click(screen.getByRole("tab", { name: "Traces" }));
    await user.click(screen.getByText("book_ride"));
    expect(screen.getByTestId("trace-drawer")).toBeInTheDocument();

    await user.keyboard("{Escape}");

    expect(screen.queryByTestId("trace-drawer")).not.toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByRole("tab", { name: "Traces" })).toBeInTheDocument();
  });

  it("closes the call drawer when no trace is open", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    renderChat({ onClose });
    await user.click(screen.getByRole("tab", { name: "Traces" }));

    await user.keyboard("{Escape}");

    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("does the same on a voice call", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    renderVoice({ onClose });
    await user.click(screen.getByRole("button", { name: "Traces" }));
    await user.click(screen.getByText("book_ride"));

    await user.keyboard("{Escape}");
    expect(screen.queryByTestId("trace-drawer")).not.toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();

    await user.keyboard("{Escape}");
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});

describe("CallDrawer: Open in Traces from a Participants step", () => {
  beforeEach(() => {
    mocks.hasWorkers = true;
  });

  it("opens the step's trace over a chat call and keeps it open", async () => {
    const user = userEvent.setup();
    renderChat();

    await user.click(screen.getByRole("tab", { name: "Participants" }));
    await user.click(screen.getByRole("button", { name: "open step trace" }));

    expect(screen.getByTestId("trace-drawer")).toBeInTheDocument();
    expect(urlHasTrace()).toBe(true);
    expect(useLLMTracingStore.getState().traceDetailDrawerOpen).toMatchObject({
      traceId: "trace-1",
      spanId: "span-7",
    });
  });

  it("opens the step's trace over a voice call and keeps it open", async () => {
    const user = userEvent.setup();
    renderVoice();

    await user.click(screen.getByRole("button", { name: "Participants" }));
    await user.click(screen.getByRole("button", { name: "open step trace" }));

    expect(screen.getByTestId("trace-drawer")).toBeInTheDocument();
    expect(urlHasTrace()).toBe(true);
    expect(useLLMTracingStore.getState().traceDetailDrawerOpen).toMatchObject({
      traceId: "trace-1",
      spanId: "span-7",
    });
  });

  it("asks the voice panel to keep Participants mounted across tabs, and not Traces", () => {
    renderVoice();
    const kept = Object.fromEntries(
      mocks.voiceTabs.map((tab) => [tab.value, Boolean(tab.keepMounted)]),
    );
    expect(kept).toEqual({
      traces: false,
      logs: false,
      workers: true,
      world_changes: false,
    });
  });
  it("does not reopen the trace on a voice call after stepping to the next call and back", async () => {
    const user = userEvent.setup();
    const { rerender } = renderVoice({ hasPrev: true, hasNext: true });
    await user.click(screen.getByRole("button", { name: "Participants" }));
    await user.click(screen.getByRole("button", { name: "open step trace" }));
    await user.keyboard("{Escape}");
    expect(screen.queryByTestId("trace-drawer")).not.toBeInTheDocument();

    const step = (task) =>
      rerender(
        <CallDrawer
          task={task}
          executionId="run-1"
          agentType="voice"
          onClose={() => {}}
          hasPrev
          hasNext
        />,
      );
    // The next call lists none of this one's traces; the panel unmounts while its detail loads.
    mocks.traces = { projectId: "hidden-project", traces: [], isError: false };
    step({ id: "voice-2", simulationCallType: "voice" });
    mocks.traces = {
      projectId: "hidden-project",
      traces: ROWS,
      isError: false,
    };
    step(voiceTask);

    expect(screen.queryByTestId("trace-drawer")).not.toBeInTheDocument();
    expect(urlHasTrace()).toBe(false);
  });
});
