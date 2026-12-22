/* eslint-disable react/prop-types */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useLLMTracingStore } from "src/sections/projects/LLMTracing/states";

// The real call drawer, Traces panel and trace-drawer header run here; only the
// data hooks and the two heavy drawers' bodies are stood in for.
const mocks = vi.hoisted(() => ({
  traces: { projectId: null, traces: [], isError: false },
  hasWorkers: false,
  voiceTabs: [],
}));

vi.mock("src/components/iconify", () => ({ default: () => <span /> }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("src/api/simulate-environments/runDetail", async (importOriginal) => {
  const actual = await importOriginal();
  // The same detail on every render, as the query cache hands it back, so the voice drawer's tab list is rebuilt
  // only when one of its inputs changes.
  const voiceDetail = {
    data: { id: "voice-1", transcript: [], actors_enabled: true },
    isPending: false,
  };
  return {
    ...actual,
    useCallDetail: () => ({ callDetail: null, isLoading: false }),
    useHasWorkers: () => mocks.hasWorkers,
    useTrialRoutes: () => ({ data: undefined }),
    // A call not read yet is pending, as the next call is while its detail loads.
    useCallExecutionV3Detail: (id) =>
      id === "voice-1" ? voiceDetail : { data: undefined, isPending: true },
    useCallTraces: () => mocks.traces,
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

const chatDrawer = (props = {}) => (
  <CallDrawer
    task={chatTask}
    executionId="run-1"
    agentType="text"
    onClose={() => {}}
    {...props}
  />
);

const voiceDrawer = (props = {}) => (
  <CallDrawer
    task={voiceTask}
    executionId="run-1"
    agentType="voice"
    onClose={() => {}}
    {...props}
  />
);

const renderChat = (props = {}) => render(chatDrawer(props));

const renderVoice = (props = {}) => render(voiceDrawer(props));

beforeEach(() => {
  mocks.traces = { projectId: "hidden-project", traces: ROWS, isError: false };
  mocks.hasWorkers = false;
});

afterEach(() => {
  useLLMTracingStore.getState().setTraceDetailDrawerOpen(null);
});

describe("CallDrawer — a call with no trace", () => {
  beforeEach(() => {
    mocks.traces = { projectId: null, traces: [], isError: false };
  });

  it("shows the Traces tab on a chat call, saying only that there is no trace", async () => {
    const user = userEvent.setup();
    renderChat();

    await user.click(screen.getByRole("tab", { name: "Traces" }));

    expect(screen.getByText("No trace for this call")).toBeInTheDocument();
    expect(screen.queryByText(/code didn't send/)).not.toBeInTheDocument();
  });

  it("shows the Traces tab on a voice call, saying only that there is no trace", async () => {
    const user = userEvent.setup();
    renderVoice();

    await user.click(screen.getByRole("button", { name: "Traces" }));

    expect(screen.getByText("No trace for this call")).toBeInTheDocument();
    expect(screen.queryByText(/code didn't send/)).not.toBeInTheDocument();
  });
});

// The chat drawer renders the Traces panel itself; the voice drawer hands it to the voice panel inside a memoised
// tab list, so every value the panel reads must also rebuild that list.
describe.each([
  { kind: "chat", drawer: chatDrawer, tabRole: "tab" },
  { kind: "voice", drawer: voiceDrawer, tabRole: "button" },
])("CallDrawer — reading a $kind call's traces again", ({ drawer, tabRole }) => {
  // One empty list across renders, as the hook keeps its rows, so a render with the hook's next answer changes only
  // what a case sets.
  const NONE = [];
  const LOAD_ERROR = "Couldn't load this call's traces.";
  const REFRESH_ERROR = "Couldn't refresh this call's traces.";
  const retryButton = () => screen.queryByRole("button", { name: "Retry" });
  const loader = () =>
    screen.queryByRole("progressbar", { name: "Loading call traces" });

  // Opens the drawer on its Traces tab with the hook answering `traces`; `answer` renders it again with the next one.
  const openTraces = async (traces) => {
    mocks.traces = traces;
    const user = userEvent.setup();
    const { rerender } = render(drawer());
    await user.click(screen.getByRole(tabRole, { name: "Traces" }));
    const answer = (next) => {
      mocks.traces = next;
      rerender(drawer());
    };
    return { user, answer };
  };

  it("offers Retry only once a read fails, and reads the call's traces again from it", async () => {
    const refetch = vi.fn();
    const empty = { projectId: null, traces: NONE, isError: false, refetch };
    const { user, answer } = await openTraces(empty);
    expect(screen.getByText("No trace for this call")).toBeInTheDocument();
    expect(retryButton()).not.toBeInTheDocument();

    answer({ ...empty, isError: true });
    expect(screen.getByText(LOAD_ERROR)).toBeInTheDocument();
    await user.click(retryButton());

    expect(refetch.mock.calls).toEqual([[]]);
  });

  it("reads again with the refetch the hook gave on its latest render", async () => {
    const first = vi.fn();
    const latest = vi.fn();
    const failed = {
      projectId: null,
      traces: NONE,
      isError: true,
      refetch: first,
    };
    const { user, answer } = await openTraces(failed);

    answer({ ...failed, refetch: latest });
    await user.click(retryButton());

    expect(latest.mock.calls).toEqual([[]]);
    expect(first).not.toHaveBeenCalled();
  });

  it("shows the loader while a retry reads, then the rows it returns", async () => {
    const refetch = vi.fn();
    const failed = {
      projectId: null,
      traces: NONE,
      isError: true,
      isFetching: false,
      refetch,
    };
    const { answer } = await openTraces(failed);
    expect(retryButton()).toBeInTheDocument();

    answer({ ...failed, isFetching: true });
    expect(loader()).toBeInTheDocument();
    expect(retryButton()).not.toBeInTheDocument();
    expect(screen.queryByText(LOAD_ERROR)).not.toBeInTheDocument();
    expect(
      screen.queryByText("No trace for this call"),
    ).not.toBeInTheDocument();

    answer({
      projectId: "hidden-project",
      traces: ROWS,
      isError: false,
      isFetching: false,
      refetch,
    });
    expect(screen.getByText("book_ride")).toBeInTheDocument();
    expect(loader()).not.toBeInTheDocument();
  });

  it("shows the loader, not that there is no trace, until the first read answers", async () => {
    const reading = {
      projectId: null,
      traces: NONE,
      isError: false,
      isLoading: true,
      isFetching: true,
      refetch: vi.fn(),
    };
    const { answer } = await openTraces(reading);
    expect(loader()).toBeInTheDocument();
    expect(
      screen.queryByText("No trace for this call"),
    ).not.toBeInTheDocument();

    answer({ ...reading, isLoading: false, isFetching: false });
    expect(screen.getByText("No trace for this call")).toBeInTheDocument();
    expect(loader()).not.toBeInTheDocument();
    expect(retryButton()).not.toBeInTheDocument();
  });

  it("keeps the cached rows when a refresh fails, says so, and reads again from its Retry", async () => {
    const refetch = vi.fn();
    const rows = {
      projectId: "hidden-project",
      traces: ROWS,
      isError: false,
      refetch,
    };
    const { user, answer } = await openTraces(rows);
    expect(screen.queryByText(REFRESH_ERROR)).not.toBeInTheDocument();
    expect(retryButton()).not.toBeInTheDocument();

    answer({ ...rows, isError: true });
    expect(screen.getByText("book_ride")).toBeInTheDocument();
    expect(screen.getByText(REFRESH_ERROR)).toBeInTheDocument();
    expect(screen.queryByText(LOAD_ERROR)).not.toBeInTheDocument();
    await user.click(retryButton());

    expect(refetch.mock.calls).toEqual([[]]);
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
