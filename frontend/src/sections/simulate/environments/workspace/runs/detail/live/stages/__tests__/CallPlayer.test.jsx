/* eslint-disable react/prop-types */
import { createElement } from "react";
import {
  afterAll,
  afterEach,
  beforeAll,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import {
  applyLiveEventsToSnapshot,
  liveTrialEvidenceKey,
} from "src/api/simulate-environments/liveRun";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { setupServer } from "msw/node";
import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";

import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
  createLiveViewHandlers,
} from "src/api/simulate-environments/__mocks__/liveView";
import { useLiveTrialEvidence } from "src/api/simulate-environments/liveRun";
import { resetStageRegistry, stageFor } from "../../stageFor";
import {
  LIVE_AGENT_CONNECTOR,
  LIVE_STAGE_TYPE,
} from "../../stageRegistry.constants";
import { RoomEvent, Track } from "livekit-client";
import {
  LIVE_LISTEN_UNAVAILABLE_REASON,
  LIVE_RUN_STATUS,
  LIVE_TRIAL_STATE,
  LIVE_VIEW_EVENT_TYPE,
} from "src/api/simulate-environments/liveRun.constants";
import {
  CALL_PLAYER_COPY,
  CALL_TIMELINE_LAYOUT,
  LISTEN_LIVE_MODE,
  LIVE_TOOL_CALL_STATUS,
  LIVE_TURN_ROLE,
} from "../callPlayer.constants";
import CallPlayer from "../CallPlayer";
import { registerCallPlayerStage } from "../registerCallPlayer";

const mockSetTime = vi.fn();
const mockMultiTrackProps = vi.fn();
const mockUseStereoChannels = vi.fn();
const livekitState = vi.hoisted(() => ({
  rooms: [],
  nextConnectError: null,
}));

vi.mock("livekit-client", () => {
  const MockRoomEvent = {
    TrackPublished: "trackPublished",
    TrackSubscribed: "trackSubscribed",
    TrackUnsubscribed: "trackUnsubscribed",
    Disconnected: "disconnected",
  };
  const MockTrack = {
    Kind: {
      Audio: "audio",
      Video: "video",
    },
  };

  class MockRoom {
    constructor(options) {
      this.options = options;
      this.listeners = new Map();
      this.remoteParticipants = new Map();
      this.connect = vi.fn(async () => {
        if (livekitState.nextConnectError) {
          const error = livekitState.nextConnectError;
          livekitState.nextConnectError = null;
          throw error;
        }
      });
      this.startAudio = vi.fn(async () => {});
      this.disconnect = vi.fn(async () => {});
      livekitState.rooms.push(this);
    }

    on(eventName, handler) {
      if (!this.listeners.has(eventName)) {
        this.listeners.set(eventName, new Set());
      }
      this.listeners.get(eventName).add(handler);
      return this;
    }

    off(eventName, handler) {
      this.listeners.get(eventName)?.delete(handler);
      return this;
    }

    emit(eventName, ...args) {
      for (const handler of Array.from(this.listeners.get(eventName) ?? [])) {
        handler(...args);
      }
    }
  }

  return {
    Room: MockRoom,
    RoomEvent: MockRoomEvent,
    Track: MockTrack,
  };
});

vi.mock(
  "src/components/multi-track-audio-player/MultiTrackAudioPlayer",
  () => ({
    default: function MockMultiTrackAudioPlayer(props) {
      mockMultiTrackProps(props);
      return createElement(
        "div",
        {
          "data-testid": "mock-multi-track-audio-player",
          "data-track-count": String(props.trackUrls?.length ?? 0),
        },
        createElement(
          "button",
          {
            type: "button",
            "data-testid": "mock-register-multitrack-instance",
            onClick: () =>
              props.onInstance?.({
                multitrack: { setTime: mockSetTime },
                wavesurfers: [{ on: vi.fn(() => vi.fn()) }],
              }),
          },
          "Init player",
        ),
        ...(props.trackUrls || []).map((track, index) =>
          createElement(
            "span",
            { key: `${track.name}-${index}` },
            `${track.name}:${track.url}`,
          ),
        ),
      );
    },
    MemoizedBarsIcon: () =>
      createElement("span", { "data-testid": "mock-bars-icon" }),
  }),
);

vi.mock("src/hooks/use-stereo-channels", () => ({
  default: (...args) => mockUseStereoChannels(...args),
}));

const testTheme = createTheme({
  palette: {
    status: {
      success: { fg: "#15803D", bg: "#F0FDF4", border: "#BBF7D0" },
      warning: { fg: "#B45309", bg: "#FFFBEB", border: "#FDE68A" },
      danger: { fg: "#B91C1C", bg: "#FEF2F2", border: "#FECACA" },
      info: { fg: "#1D4ED8", bg: "#EFF6FF", border: "#BFDBFE" },
      neutral: { fg: "#52525B", bg: "#F4F4F5", border: "#E4E4E7" },
      discovery: { fg: "#573FCC", bg: "#F5F3FF", border: "#D7D0FF" },
    },
    border: {
      default: "#E4E4E7",
      selected: "#7857FC",
    },
    background: {
      paper: "#FFFFFF",
      neutral: "#FAFAFA",
    },
    text: {
      primary: "#18181B",
      secondary: "#52525B",
      tertiary: "#71717A",
    },
  },
  typography: {
    s1: { fontSize: "0.75rem", lineHeight: "18px" },
    s2: { fontSize: "0.6875rem", lineHeight: "16px" },
    s3: { fontSize: "0.6875rem", lineHeight: "16px" },
    code_sm: {
      fontSize: "0.6875rem",
      lineHeight: "16px",
      fontFamily: "ui-monospace, Menlo, monospace",
    },
  },
});

const server = setupServer(...createLiveViewHandlers());

// Preload the OpenAPI contract so the first axios request avoids dynamic-import latency.
beforeAll(() => loadOpenApiContract());

beforeAll(() => {
  server.listen({ onUnhandledRequest: "error" });
});

afterAll(() => {
  server.close();
});

afterEach(() => {
  server.resetHandlers();
  livekitState.rooms.length = 0;
  livekitState.nextConnectError = null;
  document
    .querySelectorAll("[data-livekit-listen-audio]")
    .forEach((element) => element.remove());
  vi.clearAllMocks();
  mockUseStereoChannels.mockReturnValue({
    assistantUrl: "",
    customerUrl: "",
    assistantPeaks: null,
    customerPeaks: null,
    loading: false,
    error: null,
  });
});

function renderWithTheme(ui) {
  return render(createElement(ThemeProvider, { theme: testTheme }, ui));
}

function createVapiRun(overrides = {}) {
  return {
    ...LIVE_VIEW_FIXTURES.snapshotRunning.run,
    ...overrides,
  };
}

function createRunningTrial(overrides = {}) {
  return {
    ...LIVE_VIEW_FIXTURES.snapshotRunning.trials[2],
    ...overrides,
  };
}

function createFinishedTrial(overrides = {}) {
  return {
    ...LIVE_VIEW_FIXTURES.snapshotRunning.trials[0],
    ended_reason: {
      code: "simulator-ended-call",
      domain: "simulator",
      text: "Caller ended the call",
    },
    ...overrides,
  };
}

describe("CallPlayer stage registration", () => {
  it("registers CallPlayer into stageFor for call stage and re-registers via registerCallPlayerStage", () => {
    registerCallPlayerStage();
    expect(
      stageFor({
        type_stage: LIVE_STAGE_TYPE.CALL,
        connector: LIVE_AGENT_CONNECTOR.VAPI,
      }).Component,
    ).toBe(CallPlayer);

    resetStageRegistry();
    expect(
      stageFor({
        type_stage: LIVE_STAGE_TYPE.CALL,
        connector: LIVE_AGENT_CONNECTOR.RETELL,
      }).Component,
    ).not.toBe(CallPlayer);

    registerCallPlayerStage();
    expect(
      stageFor({
        type_stage: LIVE_STAGE_TYPE.CALL,
        connector: LIVE_AGENT_CONNECTOR.PHONE,
      }).Component,
    ).toBe(CallPlayer);
  });
});

describe("CallPlayer live state and growing turns", () => {
  it("grows smoothly as live scenario_turn payloads arrive and never displays prototype turn-limit bugs", () => {
    const run = createVapiRun();
    const trial = createRunningTrial();
    const firstEvidence = {
      ...LIVE_VIEW_FIXTURES.trialEvidenceLive,
      turns: [LIVE_VIEW_FIXTURES.trialEvidenceLive.turns[0]],
    };

    const { rerender } = renderWithTheme(
      createElement(CallPlayer, {
        run,
        trial,
        evidence: firstEvidence,
        isLive: true,
      }),
    );

    expect(screen.getByTestId("call-player-time")).toHaveTextContent(
      "0:03 · live",
    );
    expect(screen.getByTestId("call-active-utterance")).toHaveTextContent(
      "Hi, I would like to cancel my annual plan and ask about a refund.",
    );
    expect(screen.getByText(CALL_PLAYER_COPY.momentsEmpty)).toBeInTheDocument();
    expect(screen.queryByText(/Hit the turn limit/i)).not.toBeInTheDocument();
    expect(screen.queryByTestId("call-ended-reason")).not.toBeInTheDocument();

    rerender(
      createElement(
        ThemeProvider,
        { theme: testTheme },
        createElement(CallPlayer, {
          run,
          trial,
          evidence: LIVE_VIEW_FIXTURES.trialEvidenceLive,
          isLive: true,
        }),
      ),
    );

    expect(screen.getByTestId("call-player-time")).toHaveTextContent(
      "0:08 · live",
    );
    expect(screen.getByTestId("call-active-utterance")).toHaveTextContent(
      "I can look up your annual subscription and check refund eligibility now.",
    );
    expect(
      within(screen.getByTestId("call-moments-panel")).getByText(
        "lookup_subscription · 185 ms",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Hit the turn limit/i)).not.toBeInTheDocument();
  });

  it("renders lanes for caller, agent, worker, and system turns", () => {
    const evidence = {
      turns: [
        LIVE_VIEW_FIXTURES.trialEvidenceLive.turns[0],
        LIVE_VIEW_FIXTURES.trialEvidenceLive.turns[1],
        LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn_handoff,
        {
          scenario_key: "billing-escalation__t1",
          turn: 3,
          role: LIVE_TURN_ROLE.SYSTEM,
          participant: "System",
          start_ms: 13800,
          end_ms: 14500,
          text: "Transferred to billing queue.",
          truncated: true,
          interrupted: false,
          tool_calls: [],
          handoff: null,
        },
      ],
      subgoals: [],
      evals: [],
      recording: null,
      listen: { available: false, url: null, reason: "not_connected" },
      final: false,
    };

    const { container } = renderWithTheme(
      createElement(CallPlayer, {
        run: createVapiRun(),
        trial: createRunningTrial(),
        evidence,
        isLive: true,
      }),
    );

    expect(container.querySelector('[data-lane-role="caller"]')).toBeTruthy();
    expect(container.querySelector('[data-lane-role="agent"]')).toBeTruthy();
    expect(container.querySelector('[data-lane-role="worker"]')).toBeTruthy();
    expect(container.querySelector('[data-lane-role="system"]')).toBeTruthy();

    const momentsPanel = screen.getByTestId("call-moments-panel");
    expect(
      within(momentsPanel).getByText(
        "Support Coordinator → Billing Specialist",
      ),
    ).toBeInTheDocument();
    expect(
      within(momentsPanel).getByText(CALL_PLAYER_COPY.cutinMarkerLabel),
    ).toBeInTheDocument();

    // Live Next flag highlights the flagged cut-in moment cleanly.
    fireEvent.click(screen.getByTestId("call-next-flag-button"));
    expect(screen.getByTestId("call-moment-cutin")).toHaveAttribute(
      "data-active",
      "true",
    );
  });

  it("auto-scrolls live transcript only while near the bottom and respects manual scroll-up", () => {
    const scrollIntoViewMock = vi.fn();
    const originalScrollIntoView = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = scrollIntoViewMock;

    try {
      const run = createVapiRun();
      const trial = createRunningTrial();
      const firstEvidence = {
        ...LIVE_VIEW_FIXTURES.trialEvidenceLive,
        turns: [LIVE_VIEW_FIXTURES.trialEvidenceLive.turns[0]],
      };

      const { rerender } = renderWithTheme(
        createElement(CallPlayer, {
          run,
          trial,
          evidence: firstEvidence,
          isLive: true,
        }),
      );

      fireEvent.click(screen.getByTestId("call-toggle-transcript-button"));
      expect(scrollIntoViewMock).toHaveBeenCalledTimes(1);
      scrollIntoViewMock.mockClear();

      // Simulate user scrolling up away from the bottom.
      const scrollContainer = screen.getByTestId("call-body-scroll");
      Object.defineProperty(scrollContainer, "scrollHeight", {
        configurable: true,
        value: 800,
      });
      Object.defineProperty(scrollContainer, "clientHeight", {
        configurable: true,
        value: 200,
      });
      Object.defineProperty(scrollContainer, "scrollTop", {
        configurable: true,
        value: 40,
      });
      fireEvent.scroll(scrollContainer);

      // A new live turn arrives while scrolled up -> must NOT yank user down.
      rerender(
        createElement(
          ThemeProvider,
          { theme: testTheme },
          createElement(CallPlayer, {
            run,
            trial,
            evidence: LIVE_VIEW_FIXTURES.trialEvidenceLive,
            isLive: true,
          }),
        ),
      );
      expect(scrollIntoViewMock).not.toHaveBeenCalled();

      // User scrolls back near bottom -> next arriving turn resumes auto-scroll.
      Object.defineProperty(scrollContainer, "scrollTop", {
        configurable: true,
        value: 580,
      });
      fireEvent.scroll(scrollContainer);

      rerender(
        createElement(
          ThemeProvider,
          { theme: testTheme },
          createElement(CallPlayer, {
            run,
            trial,
            evidence: {
              ...LIVE_VIEW_FIXTURES.trialEvidenceLive,
              turns: [
                ...LIVE_VIEW_FIXTURES.trialEvidenceLive.turns,
                {
                  scenario_key: "cancel-subscription__t1",
                  turn: 2,
                  role: LIVE_TURN_ROLE.CALLER,
                  participant: "Detail-oriented subscriber",
                  start_ms: 9200,
                  end_ms: 11000,
                  text: "Thank you for checking.",
                  truncated: false,
                  interrupted: false,
                  tool_calls: [],
                  handoff: null,
                },
              ],
            },
            isLive: true,
          }),
        ),
      );
      expect(scrollIntoViewMock).toHaveBeenCalledTimes(1);
    } finally {
      Element.prototype.scrollIntoView = originalScrollIntoView;
    }
  });
});

describe("CallPlayer Vapi Listen live and containment", () => {
  it("enables Listen live only for Vapi with available URL, manages socket lifecycle, and never leaks listen.url", () => {
    const createdSockets = [];
    class MockWebSocket {
      constructor(url) {
        this.url = url;
        this.binaryType = "";
        this.closed = false;
        createdSockets.push(this);
      }

      close() {
        this.closed = true;
      }
    }
    class MockAudioContext {
      constructor() {
        this.currentTime = 0;
        this.destination = {};
        this.closed = false;
      }

      createGain() {
        return {
          gain: { value: 1 },
          connect: vi.fn(),
        };
      }

      close() {
        this.closed = true;
      }
    }
    vi.stubGlobal("WebSocket", MockWebSocket);
    vi.stubGlobal("AudioContext", MockAudioContext);
    const consoleSpy = vi.spyOn(console, "log").mockImplementation(() => {});

    try {
      const secretUrl = LIVE_VIEW_FIXTURES.trialEvidenceLive.listen.url;
      const { container, unmount } = renderWithTheme(
        createElement(CallPlayer, {
          run: createVapiRun(),
          trial: createRunningTrial(),
          evidence: LIVE_VIEW_FIXTURES.trialEvidenceLive,
          isLive: true,
        }),
      );

      const listenButton = screen.getByTestId("call-listen-live-button");
      expect(listenButton).toBeEnabled();
      expect(listenButton).toHaveTextContent(CALL_PLAYER_COPY.listenLiveLabel);

      // Capability URL must never appear in DOM markup or console logs.
      expect(container.innerHTML).not.toContain(secretUrl);
      expect(container.innerHTML).not.toContain("sig=exampletoken");

      fireEvent.click(listenButton);
      expect(createdSockets).toHaveLength(1);
      expect(createdSockets[0].url).toBe(secretUrl);

      act(() => {
        createdSockets[0].onopen?.();
      });
      expect(listenButton).toHaveTextContent(CALL_PLAYER_COPY.listeningLabel);

      fireEvent.click(listenButton);
      expect(createdSockets[0].closed).toBe(true);
      expect(listenButton).toHaveTextContent(CALL_PLAYER_COPY.listenLiveLabel);

      // Starting again then unmounting must close the live audio socket.
      fireEvent.click(listenButton);
      expect(createdSockets).toHaveLength(2);
      unmount();
      expect(createdSockets[1].closed).toBe(true);
      expect(consoleSpy).not.toHaveBeenCalled();
    } finally {
      vi.unstubAllGlobals();
      consoleSpy.mockRestore();
    }
  });

  it("disables Listen live with 'Plays when the call ends' tooltip for non-Vapi connectors", async () => {
    const retellRun = createVapiRun({
      agent: {
        type_stage: LIVE_STAGE_TYPE.CALL,
        connector: LIVE_AGENT_CONNECTOR.RETELL,
        provider: LIVE_AGENT_CONNECTOR.RETELL,
        multi_agent: false,
      },
    });
    const evidenceEvenWithUrl = {
      ...LIVE_VIEW_FIXTURES.trialEvidenceLive,
      listen: {
        available: true,
        url: "wss://should-never-open.example/stream",
        reason: null,
      },
    };

    renderWithTheme(
      createElement(CallPlayer, {
        run: retellRun,
        trial: createRunningTrial(),
        evidence: evidenceEvenWithUrl,
        isLive: true,
      }),
    );

    const listenButton = screen.getByTestId("call-listen-live-button");
    expect(listenButton).toBeDisabled();

    fireEvent.mouseOver(listenButton.parentElement);
    expect(
      await screen.findByText(CALL_PLAYER_COPY.listenLiveTooltipUnavailable),
    ).toBeInTheDocument();
  });

  it("disables Listen live with 'Plays when the call ends' tooltip when Vapi listen is unavailable", async () => {
    renderWithTheme(
      createElement(CallPlayer, {
        run: createVapiRun(),
        trial: createRunningTrial(),
        evidence: {
          ...LIVE_VIEW_FIXTURES.trialEvidenceLive,
          listen: { available: false, url: null, reason: "not_connected" },
        },
        isLive: true,
      }),
    );

    const listenButton = screen.getByTestId("call-listen-live-button");
    expect(listenButton).toBeDisabled();

    fireEvent.mouseOver(listenButton.parentElement);
    expect(
      await screen.findByText(CALL_PLAYER_COPY.listenLiveTooltipUnavailable),
    ).toBeInTheDocument();
  });

  it("aborts BEFORE opening Vapi WebSocket when AudioContext is unavailable or constructor throws", () => {
    const createdSockets = [];
    class GuardWebSocket {
      constructor(url) {
        createdSockets.push(url);
      }

      close() {}
    }

    vi.stubGlobal("WebSocket", GuardWebSocket);
    vi.stubGlobal("AudioContext", undefined);
    vi.stubGlobal("webkitAudioContext", undefined);
    try {
      const { rerender } = renderWithTheme(
        createElement(CallPlayer, {
          run: createVapiRun(),
          trial: createRunningTrial(),
          evidence: LIVE_VIEW_FIXTURES.trialEvidenceLive,
          isLive: true,
        }),
      );

      fireEvent.click(screen.getByTestId("call-listen-live-button"));
      expect(createdSockets).toHaveLength(0);
      expect(
        screen.getByText(CALL_PLAYER_COPY.listenLiveStreamError),
      ).toBeInTheDocument();

      vi.stubGlobal("AudioContext", function ThrowingAudioContext() {
        throw new Error("AudioContext blocked");
      });
      rerender(
        createElement(
          ThemeProvider,
          { theme: testTheme },
          createElement(CallPlayer, {
            run: createVapiRun(),
            trial: createRunningTrial({ call_execution_id: "call-throw-ac" }),
            evidence: LIVE_VIEW_FIXTURES.trialEvidenceLive,
            isLive: true,
          }),
        ),
      );

      fireEvent.click(screen.getByTestId("call-listen-live-button"));
      expect(createdSockets).toHaveLength(0);
      expect(
        screen.getByText(CALL_PLAYER_COPY.listenLiveStreamError),
      ).toBeInTheDocument();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("gates Listen live on listen.expires_at, shows expired tooltip, refuses expired capabilities, and invalidates trial evidence", async () => {
    const createdSockets = [];
    class ExpiryGuardWebSocket {
      constructor(url) {
        createdSockets.push(url);
      }

      close() {}
    }
    vi.stubGlobal("WebSocket", ExpiryGuardWebSocket);
    vi.stubGlobal("AudioContext", function OkAudioContext() {
      this.currentTime = 0;
      this.destination = {};
      this.createGain = () => ({ gain: { value: 1 }, connect: vi.fn() });
      this.close = vi.fn();
    });

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const run = createVapiRun();
    const trial = createRunningTrial();
    const expiredIso = new Date(Date.now() - 60_000).toISOString();

    try {
      render(
        createElement(
          QueryClientProvider,
          { client: queryClient },
          createElement(
            ThemeProvider,
            { theme: testTheme },
            createElement(CallPlayer, {
              run,
              trial,
              evidence: {
                ...LIVE_VIEW_FIXTURES.trialEvidenceLive,
                listen: {
                  ...LIVE_VIEW_FIXTURES.trialEvidenceLive.listen,
                  expires_at: expiredIso,
                },
              },
              isLive: true,
            }),
          ),
        ),
      );

      const listenButton = screen.getByTestId("call-listen-live-button");
      expect(listenButton).toBeDisabled();
      expect(createdSockets).toHaveLength(0);
      expect(invalidateSpy).toHaveBeenCalledWith({
        queryKey: liveTrialEvidenceKey(
          run.test_execution_id,
          trial.call_execution_id,
        ),
      });

      fireEvent.mouseOver(listenButton.parentElement);
      expect(await screen.findByText(/link expired/i)).toBeInTheDocument();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("automatically disables Listen live and prompts refetch once a future listen.expires_at elapses", () => {
    vi.useFakeTimers();
    const baseNow = new Date("2026-12-05T10:00:00.000Z");
    vi.setSystemTime(baseNow);

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const run = createVapiRun();
    const trial = createRunningTrial();
    const soonIso = new Date(baseNow.getTime() + 5000).toISOString();

    try {
      render(
        createElement(
          QueryClientProvider,
          { client: queryClient },
          createElement(
            ThemeProvider,
            { theme: testTheme },
            createElement(CallPlayer, {
              run,
              trial,
              evidence: {
                ...LIVE_VIEW_FIXTURES.trialEvidenceLive,
                listen: {
                  available: true,
                  mode: LISTEN_LIVE_MODE.LIVEKIT,
                  livekit_url: "wss://livekit.simulate.example",
                  livekit_token: "livekit-short-lived-token",
                  expires_at: soonIso,
                  reason: null,
                },
              },
              isLive: true,
            }),
          ),
        ),
      );

      const listenButton = screen.getByTestId("call-listen-live-button");
      expect(listenButton).toBeEnabled();
      expect(invalidateSpy).not.toHaveBeenCalled();

      act(() => {
        vi.advanceTimersByTime(5000);
      });

      expect(listenButton).toBeDisabled();
      expect(invalidateSpy).toHaveBeenCalledWith({
        queryKey: liveTrialEvidenceKey(
          run.test_execution_id,
          trial.call_execution_id,
        ),
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps an already-connected LiveKit Listen live session active when expires_at passes and stops only on available:false or call end", async () => {
    vi.useFakeTimers();
    const baseNow = new Date("2026-12-05T10:00:00.000Z");
    vi.setSystemTime(baseNow);

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const run = createVapiRun({
      agent: {
        type_stage: LIVE_STAGE_TYPE.CALL,
        connector: LIVE_AGENT_CONNECTOR.LIVEKIT,
        provider: LIVE_AGENT_CONNECTOR.LIVEKIT,
        multi_agent: false,
      },
    });
    const trial = createRunningTrial({ call_execution_id: "call-lk-survive" });
    const soonIso = new Date(baseNow.getTime() + 5000).toISOString();
    const evidence = {
      ...LIVE_VIEW_FIXTURES.trialEvidenceLive,
      listen: {
        available: true,
        mode: LISTEN_LIVE_MODE.LIVEKIT,
        livekit_url: "wss://livekit.simulate.example",
        livekit_token: "livekit-short-lived-token",
        expires_at: soonIso,
        reason: null,
      },
    };

    try {
      const { rerender } = render(
        createElement(
          QueryClientProvider,
          { client: queryClient },
          createElement(
            ThemeProvider,
            { theme: testTheme },
            createElement(CallPlayer, {
              run,
              trial,
              evidence,
              serverNow: baseNow.toISOString(),
              isLive: true,
            }),
          ),
        ),
      );

      const listenButton = screen.getByTestId("call-listen-live-button");
      fireEvent.click(listenButton);
      await act(async () => {
        await Promise.resolve();
      });

      expect(livekitState.rooms).toHaveLength(1);
      const room = livekitState.rooms[0];
      expect(listenButton).toHaveTextContent(CALL_PLAYER_COPY.listeningLabel);

      act(() => {
        vi.advanceTimersByTime(60_000);
      });

      expect(room.disconnect).not.toHaveBeenCalled();
      expect(listenButton).toBeEnabled();
      expect(listenButton).toHaveTextContent(CALL_PLAYER_COPY.listeningLabel);
      expect(invalidateSpy).not.toHaveBeenCalled();

      rerender(
        createElement(
          QueryClientProvider,
          { client: queryClient },
          createElement(
            ThemeProvider,
            { theme: testTheme },
            createElement(CallPlayer, {
              run,
              trial,
              evidence: {
                ...evidence,
                listen: {
                  ...evidence.listen,
                  available: false,
                  reason: LIVE_LISTEN_UNAVAILABLE_REASON.CALL_ENDED,
                },
              },
              serverNow: new Date(baseNow.getTime() + 60_000).toISOString(),
              isLive: true,
            }),
          ),
        ),
      );

      expect(room.disconnect).toHaveBeenCalledWith(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps an already-connected Vapi WebSocket Listen live session active when expires_at passes", () => {
    vi.useFakeTimers();
    const baseNow = new Date("2026-12-05T10:00:00.000Z");
    vi.setSystemTime(baseNow);

    const sockets = [];
    class SurviveExpiryWebSocket {
      constructor(url) {
        this.url = url;
        this.close = vi.fn();
        sockets.push(this);
      }
    }
    vi.stubGlobal("WebSocket", SurviveExpiryWebSocket);
    vi.stubGlobal("AudioContext", function OkAudioContext() {
      this.currentTime = 0;
      this.destination = {};
      this.createGain = () => ({ gain: { value: 1 }, connect: vi.fn() });
      this.close = vi.fn();
    });

    const run = createVapiRun();
    const trial = createRunningTrial({ call_execution_id: "call-vapi-survive" });
    const soonIso = new Date(baseNow.getTime() + 5000).toISOString();
    const evidence = {
      ...LIVE_VIEW_FIXTURES.trialEvidenceLive,
      listen: {
        ...LIVE_VIEW_FIXTURES.trialEvidenceLive.listen,
        expires_at: soonIso,
      },
    };

    try {
      const { rerender } = renderWithTheme(
        createElement(CallPlayer, {
          run,
          trial,
          evidence,
          serverNow: baseNow.toISOString(),
          isLive: true,
        }),
      );

      const listenButton = screen.getByTestId("call-listen-live-button");
      fireEvent.click(listenButton);
      expect(sockets).toHaveLength(1);
      act(() => {
        sockets[0].onopen?.();
      });
      expect(listenButton).toHaveTextContent(CALL_PLAYER_COPY.listeningLabel);

      act(() => {
        vi.advanceTimersByTime(60_000);
      });

      expect(sockets[0].close).not.toHaveBeenCalled();
      expect(listenButton).toBeEnabled();
      expect(listenButton).toHaveTextContent(CALL_PLAYER_COPY.listeningLabel);

      rerender(
        createElement(
          ThemeProvider,
          { theme: testTheme },
          createElement(CallPlayer, {
            run,
            trial: { ...trial, state: LIVE_TRIAL_STATE.DONE },
            evidence: { ...evidence, final: true },
            serverNow: new Date(baseNow.getTime() + 60_000).toISOString(),
            isLive: false,
          }),
        ),
      );
      expect(sockets[0].close).toHaveBeenCalledTimes(1);
    } finally {
      vi.unstubAllGlobals();
      vi.useRealTimers();
    }
  });

  it("offsets listen.expires_at against serverNow so a client clock ahead of the server does not falsely expire or refetch", () => {
    vi.useFakeTimers();
    const serverNow = new Date("2026-12-05T10:00:00.000Z");
    const clientSkewedAhead = new Date("2026-12-05T10:10:00.000Z");
    vi.setSystemTime(clientSkewedAhead);

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const run = createVapiRun();
    const trial = createRunningTrial({ call_execution_id: "call-skew-1" });
    const expiresAt = new Date(serverNow.getTime() + 30_000).toISOString();

    try {
      render(
        createElement(
          QueryClientProvider,
          { client: queryClient },
          createElement(
            ThemeProvider,
            { theme: testTheme },
            createElement(CallPlayer, {
              run,
              trial,
              serverNow: serverNow.toISOString(),
              evidence: {
                ...LIVE_VIEW_FIXTURES.trialEvidenceLive,
                listen: {
                  available: true,
                  mode: LISTEN_LIVE_MODE.LIVEKIT,
                  livekit_url: "wss://livekit.simulate.example",
                  livekit_token: "livekit-server-skew-token",
                  expires_at: expiresAt,
                  reason: null,
                },
              },
              isLive: true,
            }),
          ),
        ),
      );

      const listenButton = screen.getByTestId("call-listen-live-button");
      expect(listenButton).toBeEnabled();
      expect(invalidateSpy).not.toHaveBeenCalled();

      act(() => {
        vi.advanceTimersByTime(29_000);
      });
      expect(listenButton).toBeEnabled();
      expect(invalidateSpy).not.toHaveBeenCalled();

      act(() => {
        vi.advanceTimersByTime(1_000);
      });
      expect(listenButton).toBeDisabled();
      expect(invalidateSpy).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("rate-limits expired listen refreshes per trial to at most once every 30 seconds", () => {
    vi.useFakeTimers();
    const baseNow = new Date("2026-12-05T10:10:00.000Z");
    vi.setSystemTime(baseNow);

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const run = createVapiRun();
    const trial = createRunningTrial({ call_execution_id: "call-rate-limit" });

    const renderWithExpiresAt = (rerenderFn, expiresAt) => {
      const element = createElement(
        QueryClientProvider,
        { client: queryClient },
        createElement(
          ThemeProvider,
          { theme: testTheme },
          createElement(CallPlayer, {
            run,
            trial,
            evidence: {
              ...LIVE_VIEW_FIXTURES.trialEvidenceLive,
              listen: {
                available: true,
                mode: LISTEN_LIVE_MODE.LIVEKIT,
                livekit_url: "wss://livekit.simulate.example",
                livekit_token: "livekit-skewed-token",
                expires_at: expiresAt,
                reason: null,
              },
            },
            isLive: true,
          }),
        ),
      );
      return rerenderFn ? rerenderFn(element) : render(element);
    };

    try {
      const { rerender } = renderWithExpiresAt(
        null,
        new Date(baseNow.getTime() - 60_000).toISOString(),
      );
      expect(invalidateSpy).toHaveBeenCalledTimes(1);

      act(() => {
        vi.advanceTimersByTime(5_000);
      });
      renderWithExpiresAt(
        rerender,
        new Date(baseNow.getTime() - 55_000).toISOString(),
      );
      expect(invalidateSpy).toHaveBeenCalledTimes(1);

      act(() => {
        vi.advanceTimersByTime(25_000);
      });
      renderWithExpiresAt(
        rerender,
        new Date(baseNow.getTime() - 30_000).toISOString(),
      );
      expect(invalidateSpy).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("CallPlayer LiveKit Listen live (universal connectors)", () => {
  function createFakeLivekitAudioTrack() {
    return {
      kind: Track.Kind.Audio,
      attach: vi.fn((element) => {
        const audioElement = element ?? document.createElement("audio");
        audioElement.play = vi.fn(() => Promise.resolve());
        audioElement.pause = vi.fn();
        return audioElement;
      }),
      detach: vi.fn(),
      setVolume: vi.fn(),
    };
  }

  function createLivekitEvidence(overrides = {}) {
    return {
      ...LIVE_VIEW_FIXTURES.trialEvidenceLive,
      listen: {
        available: true,
        mode: LISTEN_LIVE_MODE.LIVEKIT,
        livekit_url: "wss://livekit.simulate.example",
        livekit_token: "eyJhbGciOiJIUzI1NiJ9.secret-retell-token",
        reason: null,
        ...overrides,
      },
    };
  }

  it("enables LiveKit Listen live for Retell/non-Vapi calls, subscribes to audio, toggles mute, stops cleanly, and never leaks credentials", async () => {
    const retellRun = createVapiRun({
      agent: {
        type_stage: LIVE_STAGE_TYPE.CALL,
        connector: LIVE_AGENT_CONNECTOR.RETELL,
        provider: LIVE_AGENT_CONNECTOR.RETELL,
        multi_agent: false,
      },
    });
    const evidence = createLivekitEvidence();
    const consoleSpy = vi.spyOn(console, "log").mockImplementation(() => {});

    try {
      const { container } = renderWithTheme(
        createElement(CallPlayer, {
          run: retellRun,
          trial: createRunningTrial(),
          evidence,
          isLive: true,
        }),
      );

      const listenButton = screen.getByTestId("call-listen-live-button");
      expect(listenButton).toBeEnabled();
      expect(listenButton).toHaveTextContent(CALL_PLAYER_COPY.listenLiveLabel);
      expect(container.innerHTML).not.toContain(evidence.listen.livekit_url);
      expect(container.innerHTML).not.toContain(evidence.listen.livekit_token);

      fireEvent.click(listenButton);
      await waitFor(() => {
        expect(listenButton).toHaveTextContent(CALL_PLAYER_COPY.listeningLabel);
      });

      expect(livekitState.rooms).toHaveLength(1);
      const room = livekitState.rooms[0];
      expect(room.connect).toHaveBeenCalledWith(
        evidence.listen.livekit_url,
        evidence.listen.livekit_token,
        { autoSubscribe: true },
      );

      const audioTrack = createFakeLivekitAudioTrack();
      act(() => {
        room.emit(RoomEvent.TrackSubscribed, audioTrack);
      });
      const attachedAudio = document.querySelector(
        "[data-livekit-listen-audio]",
      );
      expect(attachedAudio).toBeTruthy();
      expect(attachedAudio.muted).toBe(false);

      const muteButton = screen.getByTestId("call-listen-mute-button");
      fireEvent.click(muteButton);
      expect(muteButton).toHaveAttribute("aria-pressed", "true");
      expect(attachedAudio.muted).toBe(true);
      expect(audioTrack.setVolume).toHaveBeenLastCalledWith(0);

      fireEvent.click(muteButton);
      expect(muteButton).toHaveAttribute("aria-pressed", "false");
      expect(attachedAudio.muted).toBe(false);
      expect(audioTrack.setVolume).toHaveBeenLastCalledWith(1);

      fireEvent.click(listenButton);
      expect(room.disconnect).toHaveBeenCalledWith(true);
      expect(audioTrack.detach).toHaveBeenCalledTimes(1);
      expect(
        document.querySelectorAll("[data-livekit-listen-audio]"),
      ).toHaveLength(0);
      expect(listenButton).toHaveTextContent(CALL_PLAYER_COPY.listenLiveLabel);
      expect(screen.queryByTestId("call-listen-mute-button")).toBeNull();
      expect(consoleSpy).not.toHaveBeenCalled();
    } finally {
      consoleSpy.mockRestore();
    }
  });

  it("auto-disconnects LiveKit Listen live on trial switch, call end (final/terminal), and unmount", async () => {
    const livekitRun = createVapiRun({
      agent: {
        type_stage: LIVE_STAGE_TYPE.CALL,
        connector: LIVE_AGENT_CONNECTOR.LIVEKIT,
        provider: LIVE_AGENT_CONNECTOR.LIVEKIT,
        multi_agent: false,
      },
    });
    const trialA = createRunningTrial({
      call_execution_id: "call-lk-a",
      scenario_key: "scenario-a__t1",
    });
    const trialB = createRunningTrial({
      call_execution_id: "call-lk-b",
      scenario_key: "scenario-b__t1",
    });
    const evidence = createLivekitEvidence();

    const { rerender, unmount } = renderWithTheme(
      createElement(CallPlayer, {
        run: livekitRun,
        trial: trialA,
        evidence,
        isLive: true,
      }),
    );

    fireEvent.click(screen.getByTestId("call-listen-live-button"));
    await waitFor(() => {
      expect(screen.getByTestId("call-listen-live-button")).toHaveTextContent(
        CALL_PLAYER_COPY.listeningLabel,
      );
    });
    const room1 = livekitState.rooms[0];
    act(() => {
      room1.emit(RoomEvent.TrackSubscribed, createFakeLivekitAudioTrack());
    });

    rerender(
      createElement(
        ThemeProvider,
        { theme: testTheme },
        createElement(CallPlayer, {
          run: livekitRun,
          trial: trialB,
          evidence,
          isLive: true,
        }),
      ),
    );
    expect(room1.disconnect).toHaveBeenCalledWith(true);
    expect(
      document.querySelectorAll("[data-livekit-listen-audio]"),
    ).toHaveLength(0);

    fireEvent.click(screen.getByTestId("call-listen-live-button"));
    await waitFor(() => {
      expect(screen.getByTestId("call-listen-live-button")).toHaveTextContent(
        CALL_PLAYER_COPY.listeningLabel,
      );
    });
    const room2 = livekitState.rooms[1];
    rerender(
      createElement(
        ThemeProvider,
        { theme: testTheme },
        createElement(CallPlayer, {
          run: livekitRun,
          trial: trialB,
          evidence: { ...evidence, final: true },
          isLive: true,
        }),
      ),
    );
    expect(room2.disconnect).toHaveBeenCalledWith(true);
    expect(
      screen.queryByText(CALL_PLAYER_COPY.listenLiveStreamError),
    ).toBeNull();

    rerender(
      createElement(
        ThemeProvider,
        { theme: testTheme },
        createElement(CallPlayer, {
          run: livekitRun,
          trial: trialB,
          evidence,
          isLive: true,
        }),
      ),
    );
    fireEvent.click(screen.getByTestId("call-listen-live-button"));
    await waitFor(() => {
      expect(screen.getByTestId("call-listen-live-button")).toHaveTextContent(
        CALL_PLAYER_COPY.listeningLabel,
      );
    });
    const room3 = livekitState.rooms[2];
    rerender(
      createElement(
        ThemeProvider,
        { theme: testTheme },
        createElement(CallPlayer, {
          run: { ...livekitRun, status: LIVE_RUN_STATUS.COMPLETED },
          trial: trialB,
          evidence,
          isLive: true,
        }),
      ),
    );
    expect(room3.disconnect).toHaveBeenCalledWith(true);

    rerender(
      createElement(
        ThemeProvider,
        { theme: testTheme },
        createElement(CallPlayer, {
          run: livekitRun,
          trial: trialB,
          evidence,
          isLive: true,
        }),
      ),
    );
    fireEvent.click(screen.getByTestId("call-listen-live-button"));
    await waitFor(() => {
      expect(screen.getByTestId("call-listen-live-button")).toHaveTextContent(
        CALL_PLAYER_COPY.listeningLabel,
      );
    });
    const room4 = livekitState.rooms[3];
    unmount();
    expect(room4.disconnect).toHaveBeenCalledWith(true);
  });

  it("shows stream error feedback on LiveKit connect error and unexpected disconnect, disables incomplete config, and preserves explicit vapi_ws mode", async () => {
    const sipRun = createVapiRun({
      agent: {
        type_stage: LIVE_STAGE_TYPE.CALL,
        connector: LIVE_AGENT_CONNECTOR.PHONE,
        provider: LIVE_AGENT_CONNECTOR.PHONE,
        multi_agent: false,
      },
    });
    const evidence = createLivekitEvidence();

    livekitState.nextConnectError = new Error("room join failed");
    const { rerender } = renderWithTheme(
      createElement(CallPlayer, {
        run: sipRun,
        trial: createRunningTrial(),
        evidence,
        isLive: true,
      }),
    );

    const listenButton = screen.getByTestId("call-listen-live-button");
    fireEvent.click(listenButton);
    expect(
      await screen.findByText(CALL_PLAYER_COPY.listenLiveStreamError),
    ).toBeInTheDocument();

    fireEvent.click(listenButton);
    await waitFor(() => {
      expect(listenButton).toHaveTextContent(CALL_PLAYER_COPY.listeningLabel);
    });
    const secondRoom = livekitState.rooms[1];
    act(() => {
      secondRoom.emit(RoomEvent.Disconnected);
    });
    expect(
      screen.getByText(CALL_PLAYER_COPY.listenLiveStreamError),
    ).toBeInTheDocument();
    expect(listenButton).toHaveTextContent(CALL_PLAYER_COPY.listenLiveLabel);

    rerender(
      createElement(
        ThemeProvider,
        { theme: testTheme },
        createElement(CallPlayer, {
          run: sipRun,
          trial: createRunningTrial(),
          evidence: createLivekitEvidence({ livekit_token: null }),
          isLive: true,
        }),
      ),
    );
    expect(screen.getByTestId("call-listen-live-button")).toBeDisabled();

    const createdSockets = [];
    class ExplicitVapiWs {
      constructor(url) {
        this.url = url;
        this.binaryType = "";
        this.closed = false;
        createdSockets.push(this);
      }

      close() {
        this.closed = true;
      }
    }
    class ExplicitMockAudioContext {
      constructor() {
        this.currentTime = 0;
        this.destination = {};
      }

      createGain() {
        return { gain: { value: 1 }, connect: vi.fn() };
      }

      close() {}
    }
    vi.stubGlobal("WebSocket", ExplicitVapiWs);
    vi.stubGlobal("AudioContext", ExplicitMockAudioContext);
    try {
      rerender(
        createElement(
          ThemeProvider,
          { theme: testTheme },
          createElement(CallPlayer, {
            run: createVapiRun(),
            trial: createRunningTrial(),
            evidence: {
              ...LIVE_VIEW_FIXTURES.trialEvidenceLive,
              listen: {
                ...LIVE_VIEW_FIXTURES.trialEvidenceLive.listen,
                mode: LISTEN_LIVE_MODE.VAPI_WS,
              },
            },
            isLive: true,
          }),
        ),
      );

      fireEvent.click(screen.getByTestId("call-listen-live-button"));
      expect(createdSockets).toHaveLength(1);
      expect(createdSockets[0].url).toBe(
        LIVE_VIEW_FIXTURES.trialEvidenceLive.listen.url,
      );
      expect(livekitState.rooms).toHaveLength(2);
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

describe("CallPlayer transcript toggle, Next flag, and finished recording playback", () => {
  const richFinishedEvidence = {
    turns: [
      {
        scenario_key: "billing-refund-eligible__t1",
        turn: 0,
        role: LIVE_TURN_ROLE.CALLER,
        participant: "Calm returning customer",
        start_ms: 0,
        end_ms: 3000,
        text: "Can I get a refund on my invoice from yesterday?",
        truncated: false,
        interrupted: false,
        tool_calls: [],
        handoff: null,
      },
      {
        scenario_key: "billing-refund-eligible__t1",
        turn: 1,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Support Agent",
        start_ms: 6200,
        end_ms: 11000,
        text: "Let me try issuing the refund right now.",
        truncated: false,
        interrupted: true,
        tool_calls: [
          {
            id: "tc_err",
            name: "issue_refund",
            status: LIVE_TOOL_CALL_STATUS.ERROR,
            latency_ms: 412,
            args_preview: '{"invoice_id":"inv_901"}',
            result_preview: '{"error":"gateway_timeout"}',
          },
        ],
        handoff: null,
      },
    ],
    subgoals: [],
    evals: [],
    recording: {
      combined_url:
        "https://storage.example/recordings/billing-refund-eligible.mp4",
      stereo_url: null,
      customer_url: null,
      assistant_url: null,
      duration_ms: 66000,
    },
    listen: {
      available: false,
      url: null,
      reason: "call_ended",
    },
    final: true,
  };

  it("toggles transcript, expands inline tool call details, and cycles Next flag across multiple flags", () => {
    renderWithTheme(
      createElement(CallPlayer, {
        run: createVapiRun(),
        trial: createFinishedTrial(),
        evidence: richFinishedEvidence,
        isLive: false,
      }),
    );

    expect(screen.getByTestId("call-flag-count")).toHaveTextContent("1 flag");
    expect(screen.getByTestId("call-player-time")).toHaveTextContent(
      "0:00 / 1:06",
    );
    expect(
      screen.queryByTestId("call-listen-live-button"),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("call-ended-reason")).toHaveTextContent(
      "Caller ended the call",
    );

    // Initialize mocked MultiTrackAudioPlayer instance so Next flag seeks it.
    fireEvent.click(screen.getByTestId("mock-register-multitrack-instance"));

    const nextFlagButton = screen.getByTestId("call-next-flag-button");
    fireEvent.click(nextFlagButton);
    expect(mockSetTime).toHaveBeenCalledTimes(1);
    const firstSeekTime = mockSetTime.mock.calls[0][0];

    fireEvent.click(nextFlagButton);
    expect(mockSetTime).toHaveBeenCalledTimes(2);
    const secondSeekTime = mockSetTime.mock.calls[1][0];
    expect(secondSeekTime).toBeGreaterThan(firstSeekTime);

    fireEvent.click(nextFlagButton);
    expect(mockSetTime).toHaveBeenCalledTimes(3);
    const thirdSeekTime = mockSetTime.mock.calls[2][0];
    expect(thirdSeekTime).toBeGreaterThan(secondSeekTime);

    // Clicking the finished timeline SVG seeks playhead and recording player.
    const timelineSvg = screen.getByTestId("call-timeline-svg");
    vi.spyOn(timelineSvg, "getBoundingClientRect").mockReturnValue({
      left: 0,
      width: 1000,
      top: 0,
      height: 150,
      right: 1000,
      bottom: 150,
      x: 0,
      y: 0,
      toJSON: () => ({}),
    });
    fireEvent.click(timelineSvg, { clientX: 500 });
    expect(mockSetTime).toHaveBeenLastCalledWith(33);
    expect(screen.getByTestId("call-player-time")).toHaveTextContent(
      "0:33 / 1:06",
    );

    // Toggle transcript and expand inline tool call details.
    const toggleButton = screen.getByTestId("call-toggle-transcript-button");
    expect(toggleButton).toHaveTextContent(
      CALL_PLAYER_COPY.showTranscriptLabel,
    );
    fireEvent.click(toggleButton);
    expect(toggleButton).toHaveTextContent(
      CALL_PLAYER_COPY.hideTranscriptLabel,
    );

    expect(screen.getByTestId("call-transcript-panel")).toBeInTheDocument();
    expect(
      screen.getByText(CALL_PLAYER_COPY.interruptedBadge),
    ).toBeInTheDocument();
    expect(screen.getByText("issue_refund")).toBeInTheDocument();

    fireEvent.click(screen.getByText("issue_refund"));
    expect(screen.getByText('{"invoice_id":"inv_901"}')).toBeInTheDocument();
    expect(screen.getByText('{"error":"gateway_timeout"}')).toBeInTheDocument();

    fireEvent.click(toggleButton);
    expect(screen.getByTestId("call-moments-panel")).toBeInTheDocument();
  });

  it("renders MultiTrackAudioPlayer for combined, separate-track, and stereo finished recordings", () => {
    const { rerender } = renderWithTheme(
      createElement(CallPlayer, {
        run: createVapiRun(),
        trial: createFinishedTrial(),
        evidence: richFinishedEvidence,
        isLive: false,
      }),
    );

    expect(screen.getByTestId("mock-multi-track-audio-player")).toHaveAttribute(
      "data-track-count",
      "1",
    );

    const separateTrackEvidence = {
      ...richFinishedEvidence,
      recording: {
        combined_url: null,
        stereo_url: null,
        customer_url: "https://storage.example/customer.wav",
        assistant_url: "https://storage.example/assistant.wav",
        duration_ms: 42000,
      },
    };

    rerender(
      createElement(
        ThemeProvider,
        { theme: testTheme },
        createElement(CallPlayer, {
          run: createVapiRun(),
          trial: createFinishedTrial(),
          evidence: separateTrackEvidence,
          isLive: false,
        }),
      ),
    );

    expect(screen.getByTestId("mock-multi-track-audio-player")).toHaveAttribute(
      "data-track-count",
      "2",
    );

    mockUseStereoChannels.mockReturnValue({
      assistantUrl: "blob:assistant-stereo",
      customerUrl: "blob:customer-stereo",
      assistantPeaks: [0.2, 0.8],
      customerPeaks: [0.1, 0.5],
      loading: false,
      error: null,
    });

    const stereoEvidence = {
      ...richFinishedEvidence,
      recording: {
        combined_url: null,
        stereo_url: "https://storage.example/stereo.wav",
        customer_url: null,
        assistant_url: null,
        duration_ms: 42000,
      },
    };

    rerender(
      createElement(
        ThemeProvider,
        { theme: testTheme },
        createElement(CallPlayer, {
          run: createVapiRun(),
          trial: createFinishedTrial(),
          evidence: stereoEvidence,
          isLive: false,
        }),
      ),
    );

    expect(screen.getByTestId("mock-multi-track-audio-player")).toHaveAttribute(
      "data-track-count",
      "2",
    );
    expect(screen.getByText(/blob:customer-stereo/)).toBeInTheDocument();
    expect(screen.getByText(/blob:assistant-stereo/)).toBeInTheDocument();
  });

  it("handles finished calls without a recording cleanly", () => {
    renderWithTheme(
      createElement(CallPlayer, {
        run: createVapiRun(),
        trial: createFinishedTrial({
          verdict: "unmeasured",
          ended_reason: {
            code: "sandbox-not-ready",
            domain: "environment",
            text: "Didn't start — the environment wasn't ready",
          },
        }),
        evidence: {
          ...richFinishedEvidence,
          turns: [],
          recording: null,
        },
        isLive: false,
      }),
    );

    expect(
      screen.queryByTestId("mock-multi-track-audio-player"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText(CALL_PLAYER_COPY.recordingUnavailable),
    ).toBeInTheDocument();
    expect(screen.getByTestId("call-ended-reason")).toHaveTextContent(
      "Didn't start — the environment wasn't ready",
    );
  });
});

describe("CallPlayer integration with useLiveTrialEvidence (MSW)", () => {
  function LiveTrialEvidenceHarness({
    executionId,
    callExecutionId,
    run,
    trial,
  }) {
    const { evidence, isLoading } = useLiveTrialEvidence(
      executionId,
      callExecutionId,
    );
    return createElement(CallPlayer, {
      run,
      trial,
      evidence,
      isLoading,
    });
  }

  it("renders live Vapi evidence fetched through useLiveTrialEvidence", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      createElement(
        QueryClientProvider,
        { client: queryClient },
        createElement(
          ThemeProvider,
          { theme: testTheme },
          createElement(LiveTrialEvidenceHarness, {
            executionId: LIVE_VIEW_IDS.testExecutionId,
            callExecutionId: LIVE_VIEW_IDS.callExecutionRunningId,
            run: createVapiRun(),
            trial: createRunningTrial(),
          }),
        ),
      ),
    );

    await waitFor(() => {
      expect(screen.getByTestId("call-player-time")).toHaveTextContent(
        "0:08 · live",
      );
    });
    expect(screen.getByTestId("call-listen-live-button")).toBeEnabled();
    expect(
      within(screen.getByTestId("call-moments-panel")).getByText(
        "lookup_subscription · 185 ms",
      ),
    ).toBeInTheDocument();
  });

  it("renders finished trial recording fetched through useLiveTrialEvidence", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      createElement(
        QueryClientProvider,
        { client: queryClient },
        createElement(
          ThemeProvider,
          { theme: testTheme },
          createElement(LiveTrialEvidenceHarness, {
            executionId: LIVE_VIEW_IDS.testExecutionId,
            callExecutionId: LIVE_VIEW_IDS.callExecutionPassedId,
            run: createVapiRun(),
            trial: createFinishedTrial(),
          }),
        ),
      ),
    );

    await waitFor(() => {
      expect(
        screen.getByTestId("mock-multi-track-audio-player"),
      ).toBeInTheDocument();
    });
    expect(screen.getByTestId("call-player-time")).toHaveTextContent(
      "0:00 / 1:06",
    );
    expect(
      screen.queryByTestId("call-listen-live-button"),
    ).not.toBeInTheDocument();
  });
});

describe("CallPlayer waveform bar density parity", () => {
  const readBarMetrics = (container, laneRole) =>
    Array.from(
      container.querySelectorAll(
        `[data-lane-role="${laneRole}"] rect[data-waveform-bar="true"]`,
      ),
    ).map((element) => ({
      x: Number(element.getAttribute("x")),
      width: Number(element.getAttribute("width")),
      height: Number(element.getAttribute("height")),
    }));

  it("renders dense continuous waveform bars on short 3-second calls with gaps only during silence", () => {
    const shortEvidence = {
      final: true,
      turns: [
        {
          scenario_key: "short__t1",
          turn: 0,
          role: LIVE_TURN_ROLE.CALLER,
          participant: "Margaret Whitaker",
          start_ms: 0,
          end_ms: 1300,
          text: "Hi, I need a quick status check.",
          truncated: false,
          interrupted: false,
          tool_calls: [],
          handoff: null,
        },
        {
          scenario_key: "short__t1",
          turn: 1,
          role: LIVE_TURN_ROLE.AGENT,
          participant: "Support Agent",
          start_ms: 1700,
          end_ms: 3000,
          text: "Your order shipped today.",
          truncated: false,
          interrupted: false,
          tool_calls: [],
          handoff: null,
        },
      ],
      recording: null,
      listen: { available: false, url: null },
    };

    const { container, rerender } = renderWithTheme(
      createElement(CallPlayer, {
        run: createVapiRun(),
        trial: createFinishedTrial(),
        evidence: shortEvidence,
      }),
    );

    const callerBars = readBarMetrics(container, LIVE_TURN_ROLE.CALLER);
    const agentBars = readBarMetrics(container, LIVE_TURN_ROLE.AGENT);

    // 1.3s of a 3s call spans ~433 viewBox units -> ~103 dense bars, never ~8 sparse sticks.
    expect(callerBars.length).toBeGreaterThanOrEqual(90);
    expect(agentBars.length).toBeGreaterThanOrEqual(90);

    for (let index = 1; index < callerBars.length; index += 1) {
      const previous = callerBars[index - 1];
      const current = callerBars[index];
      const gap = current.x - (previous.x + previous.width);
      expect(gap).toBeGreaterThan(0.5);
      expect(gap).toBeLessThan(2.5);
    }

    // Real silence window between 1.3s (433.3) and 1.7s (566.7) has no bars on either lane.
    const allBars = [...callerBars, ...agentBars];
    allBars.forEach((bar) => {
      expect(bar.x).toBeGreaterThanOrEqual(0);
      expect(bar.x + bar.width).toBeLessThanOrEqual(
        CALL_TIMELINE_LAYOUT.VIEWBOX_WIDTH + 0.01,
      );
      const barCenter = bar.x + bar.width / 2;
      expect(barCenter < 434 || barCenter > 566).toBe(true);
    });

    // Re-rendering with the same call stays deterministic without flicker.
    rerender(
      createElement(
        ThemeProvider,
        { theme: testTheme },
        createElement(CallPlayer, {
          run: createVapiRun(),
          trial: createFinishedTrial(),
          evidence: shortEvidence,
        }),
      ),
    );
    expect(readBarMetrics(container, LIVE_TURN_ROLE.CALLER)).toEqual(
      callerBars,
    );
    expect(readBarMetrics(container, LIVE_TURN_ROLE.AGENT)).toEqual(agentBars);
  });

  it("maintains consistent non-overlapping bar density on long 60-second calls", () => {
    const longEvidence = {
      final: true,
      turns: [
        {
          scenario_key: "long__t1",
          turn: 0,
          role: LIVE_TURN_ROLE.CALLER,
          participant: "Margaret Whitaker",
          start_ms: 0,
          end_ms: 6000,
          text: "I have a detailed billing question about my last three invoices.",
          truncated: false,
          interrupted: false,
          tool_calls: [],
          handoff: null,
        },
        {
          scenario_key: "long__t1",
          turn: 1,
          role: LIVE_TURN_ROLE.AGENT,
          participant: "Support Agent",
          start_ms: 8000,
          end_ms: 16000,
          text: "Let me pull up each of those invoices and walk through the charges.",
          truncated: false,
          interrupted: false,
          tool_calls: [],
          handoff: null,
        },
        {
          scenario_key: "long__t1",
          turn: 2,
          role: LIVE_TURN_ROLE.CALLER,
          participant: "Margaret Whitaker",
          start_ms: 54000,
          end_ms: 60000,
          text: "That clears everything up, thank you.",
          truncated: false,
          interrupted: false,
          tool_calls: [],
          handoff: null,
        },
      ],
      recording: { duration_ms: 60000 },
      listen: { available: false, url: null },
    };

    const { container } = renderWithTheme(
      createElement(CallPlayer, {
        run: createVapiRun(),
        trial: createFinishedTrial(),
        evidence: longEvidence,
      }),
    );

    const agentBars = readBarMetrics(container, LIVE_TURN_ROLE.AGENT);
    // 8s turn of 60s spans ~133.3 viewBox units -> ~32 bars at ~4.2-unit pitch.
    expect(agentBars.length).toBeGreaterThanOrEqual(28);
    expect(agentBars.length).toBeLessThanOrEqual(36);

    for (let index = 1; index < agentBars.length; index += 1) {
      const previous = agentBars[index - 1];
      const current = agentBars[index];
      const gap = current.x - (previous.x + previous.width);
      expect(gap).toBeGreaterThan(0.5);
      expect(gap).toBeLessThan(2.5);
      expect(current.width).toBeGreaterThanOrEqual(
        CALL_TIMELINE_LAYOUT.MIN_WAVEFORM_BAR_WIDTH,
      );
      expect(current.width).toBeLessThanOrEqual(
        CALL_TIMELINE_LAYOUT.MAX_WAVEFORM_BAR_WIDTH,
      );
    }
  });

  it("keeps Listen live enabled and does not refresh when a WS event carries a guest timestamp 10 minutes in the future", () => {
    vi.useFakeTimers();
    const restServerNow = new Date("2026-12-05T10:00:00.000Z");
    vi.setSystemTime(restServerNow);

    const skewedGuestEventAt = new Date(
      restServerNow.getTime() + 600_000,
    ).toISOString();
    const listenExpiresAt = new Date(
      restServerNow.getTime() + 300_000,
    ).toISOString();

    const baseSnapshot = {
      ...LIVE_VIEW_FIXTURES.snapshotRunning,
      server_now: restServerNow.toISOString(),
    };
    const updatedSnapshot = applyLiveEventsToSnapshot(baseSnapshot, [
      {
        seq: 19,
        type: LIVE_VIEW_EVENT_TYPE.SCENARIO_TURN,
        at: skewedGuestEventAt,
        scenario_key: "cancel-subscription__t1",
        payload: {
          ...LIVE_VIEW_FIXTURES.alkV14Events.scenario_turn,
          turn: 2,
          role: LIVE_TURN_ROLE.AGENT,
        },
      },
    ]);

    expect(updatedSnapshot.server_now).toBe(restServerNow.toISOString());

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const run = createVapiRun();
    const trial = createRunningTrial({ call_execution_id: "call-guest-skew" });

    try {
      render(
        createElement(
          QueryClientProvider,
          { client: queryClient },
          createElement(
            ThemeProvider,
            { theme: testTheme },
            createElement(CallPlayer, {
              run,
              trial,
              serverNow: updatedSnapshot.server_now,
              evidence: {
                ...LIVE_VIEW_FIXTURES.trialEvidenceLive,
                listen: {
                  available: true,
                  mode: LISTEN_LIVE_MODE.LIVEKIT,
                  livekit_url: "wss://livekit.simulate.example",
                  livekit_token: "livekit-guest-skew-token",
                  expires_at: listenExpiresAt,
                  reason: null,
                },
              },
              isLive: true,
            }),
          ),
        ),
      );

      const listenButton = screen.getByTestId("call-listen-live-button");
      expect(listenButton).toBeEnabled();
      expect(invalidateSpy).not.toHaveBeenCalled();

      act(() => {
        vi.advanceTimersByTime(60_000);
      });
      expect(listenButton).toBeEnabled();
      expect(invalidateSpy).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("renders an error alert with retry action when evidence fails with nothing cached", () => {
    const onRetryEvidence = vi.fn();

    renderWithTheme(
      createElement(CallPlayer, {
        run: createVapiRun(),
        trial: createFinishedTrial(),
        evidence: null,
        isLive: false,
        isLoading: false,
        isFetching: false,
        isEvidenceError: true,
        onRetryEvidence,
      }),
    );

    expect(screen.getByTestId("call-evidence-error")).toBeInTheDocument();
    expect(
      screen.getByTestId("call-evidence-error"),
    ).toHaveTextContent(CALL_PLAYER_COPY.evidenceErrorTitle);
    expect(
      screen.queryByText(CALL_PLAYER_COPY.recordingUnavailable),
    ).toBeNull();
    expect(screen.queryByText(CALL_PLAYER_COPY.momentsEmpty)).toBeNull();

    fireEvent.click(screen.getByTestId("call-evidence-retry"));
    expect(onRetryEvidence).toHaveBeenCalledTimes(1);
  });

  it.each([LIVE_AGENT_CONNECTOR.RETELL, LIVE_AGENT_CONNECTOR.PHONE])(
    "keeps Listen live disabled with Plays when the call ends tooltip for unsupported connector %s",
    async (connector) => {
      const unsupportedRun = {
        ...createVapiRun(),
        agent: {
          type_stage: LIVE_STAGE_TYPE.CALL,
          connector,
          provider: connector,
          multi_agent: false,
        },
        listen_live: {
          available: false,
          supported: false,
          reason: "unsupported_connector",
        },
      };
      renderWithTheme(
        createElement(CallPlayer, {
          run: unsupportedRun,
          trial: createRunningTrial({
            call_execution_id: `call-${connector}-unsupported`,
          }),
          evidence: {
            ...LIVE_VIEW_FIXTURES.trialEvidenceLive,
            listen: {
              available: false,
              mode: null,
              provider: connector,
              url: null,
              livekit_url: null,
              livekit_token: null,
              expires_at: null,
              reason: "unsupported_connector",
            },
          },
          isLive: true,
        }),
      );

      const listenButton = screen.getByTestId("call-listen-live-button");
      expect(listenButton).toBeDisabled();
      fireEvent.mouseOver(listenButton.parentElement);
      expect(
        await screen.findByText(CALL_PLAYER_COPY.listenLiveTooltipUnavailable),
      ).toBeInTheDocument();
    },
  );

  it("uses dark-mode status.discovery.solid for Agent waveform bars distinct from the playhead line", () => {
    const darkPalette = palette("dark");
    const darkTheme = createTheme({
      palette: { ...darkPalette, mode: "dark" },
    });

    const { container } = render(
      createElement(
        ThemeProvider,
        { theme: darkTheme },
        createElement(CallPlayer, {
          run: createVapiRun(),
          trial: createRunningTrial({ call_execution_id: "call-dark-wave" }),
          evidence: {
            ...LIVE_VIEW_FIXTURES.trialEvidenceLive,
            recording: null,
          },
          isLive: true,
        }),
      ),
    );

    const agentBar = container.querySelector(
      `g[data-lane-role="${LIVE_TURN_ROLE.AGENT}"] rect[data-waveform-bar="true"]`,
    );
    const playheadLine = container.querySelector(
      '[data-testid="call-playhead-line"]',
    );
    expect(agentBar).not.toBeNull();
    expect(playheadLine).not.toBeNull();
    expect(agentBar.getAttribute("fill")).toBe(
      darkTheme.palette.status.discovery.solid,
    );
    expect(playheadLine.getAttribute("stroke")).toBe(
      darkTheme.palette.text.primary,
    );
    expect(agentBar.getAttribute("fill")).not.toBe(
      playheadLine.getAttribute("stroke"),
    );
  });
});
