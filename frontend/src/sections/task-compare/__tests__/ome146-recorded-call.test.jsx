import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { SnackbarProvider } from "notistack";
import { MemoryRouter, useLocation } from "react-router-dom";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import ModalityLens from "src/sections/common/Lenses/ModalityLens";
import { VOICE_CALLS } from "src/test-fixtures/voice-calls";
import { palette } from "src/theme/palette";
import { handleError } from "src/utils/queryErrorHandler";
import { afterEach, expect, it, vi } from "vitest";
import TaskCompareWorkspace from "../TaskCompareWorkspace";

const { get, enqueueSnackbar, players } = vi.hoisted(() => ({
  get: vi.fn(),
  enqueueSnackbar: vi.fn(),
  players: [],
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar,
}));
// jsdom cannot decode audio. Keep the real player and SyncClock, but supply
// a deterministic media adapter at the WaveSurfer library boundary.
vi.mock("wavesurfer-multitrack", () => ({
  default: class MultiTrack {
    constructor(tracks, { container }) {
      this.tracks = tracks;
      this.container = container;
      this.events = new Map();
      this.ready = [];
      this.media = tracks.map(() => ({ currentTime: 0, paused: true }));
      this.wavesurfers = this.media.map((medium, index) => ({
        getDuration: () => 80,
        getMediaElement: () => medium,
        on: (event, cb) => {
          if (event === "ready") this.ready[index] = cb;
        },
      }));
      this.play = vi.fn(() =>
        this.media.forEach((medium) => {
          medium.paused = false;
        }),
      );
      this.pause = vi.fn(() =>
        this.media.forEach((medium) => {
          medium.paused = true;
        }),
      );
      this.setTime = vi.fn();
      this.zoom = vi.fn();
      this.destroy = vi.fn();
      players.push(this);
      queueMicrotask(() => {
        this.events.get("canplay")?.();
        this.ready.forEach((cb) => cb());
      });
    }
    on(event, cb) {
      this.events.set(event, cb);
    }
  },
}));

const DATASET = "01300000-0000-4000-8000-000000000001";
const ROW = "01300000-0000-4000-8000-000000000002";
const RUNS = ["First", "Second", "Text-only", "Provider"].map((name, i) => ({
  run_id: `01300000-0000-4000-8000-00000000001${i}`,
  label: `#${i + 1}`,
  name: `${name} run with a long customer support configuration name`,
  kind: "execution",
}));
const CALLS = [VOICE_CALLS.A, VOICE_CALLS.B, VOICE_CALLS.A, VOICE_CALLS.B].map(
  (value, i) => ({
    ...value,
    call_id: `recording-${i}`,
    duration_ms: i ? 75000 : 80000,
    depth: i === 2 ? "text_only" : "full_voice",
    ...(i === 3 && {
      ended_reason: "Provider stopped connecting to the inbound support queue",
      latency_source: "provider",
    }),
    recording:
      i > 1
        ? null
        : {
            caller: { url: `data:audio/wav,caller-${i}` },
            agent: { url: `data:audio/wav,agent-${i}` },
          },
  }),
);
const RUN_IDS = RUNS.map((run) => run.run_id).join(",");
const theme = createTheme({ palette: palette("light") });
const reply = (result) => ({ data: { status: true, result } });

let client;
const observed = new Set();
function LocationProbe() {
  return (
    <div hidden data-testid="location">
      {useLocation().search}
    </div>
  );
}

async function mount({
  width = 390,
  desktop = false,
  noAudio = false,
  same = false,
} = {}) {
  vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
    media: query,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    matches: [...query.matchAll(/\((min|max)-width:\s*([\d.]+)px\)/g)].every(
      ([, bound, px]) => (bound === "min" ? width >= +px : width <= +px),
    ),
  }));
  vi.stubGlobal(
    "ResizeObserver",
    class {
      constructor(callback) {
        this.callback = callback;
      }
      observe(element) {
        this.element = element;
        observed.add(this);
      }
      disconnect() {
        observed.delete(this);
      }
    },
  );
  let calls = same
    ? CALLS.map((call) => ({ ...CALLS[0], call_id: call.call_id }))
    : CALLS;
  if (noAudio)
    calls = calls.map((call) => ({
      ...call,
      recording: null,
      depth: "text_only",
    }));
  get.mockImplementation(async (url, { params } = {}) => {
    if (url.endsWith("/task-compare/review/")) return reply({ rows: {} });
    if (url.endsWith("/task-compare/"))
      return reply({
        row: {
          id: ROW,
          label: "Task 1",
          title: "Recorded support call",
          checks: [],
        },
        lanes: RUNS.map((run, i) => ({
          ...run,
          ran_row: true,
          selected_trial: 1,
          trials: [
            {
              trial: 1,
              outcome: ["pass", "fail", "unknown", "unknown"][i],
              output: calls[i],
              output_kind: "call",
              ...(i === 1 && {
                scores: Object.fromEntries(
                  [0, 1, 2].map((n) => [
                    n,
                    {
                      name: `Long failed check ${n} about verifying the answer against the complete policy`,
                      status: "failed",
                    },
                  ]),
                ),
              }),
            },
          ],
        })),
      });
    if (url.endsWith("/runs/"))
      return reply({
        results: RUNS,
        count: RUNS.length,
        offset: 0,
        has_more: false,
      });
    if (url.endsWith("/results/analysis/")) return reply({ root_causes: [] });
    if (url.endsWith("/results/"))
      return reply({
        rows: [],
        total: 0,
        pagination: { page: 0, has_more: false },
        scope: { complete: true },
      });
    if (url.endsWith("/capabilities/")) return { data: { features: {} } };
    throw new Error(`Unexpected GET: ${url} ${JSON.stringify(params)}`);
  });
  client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    defaultOptions: {
      queries: {
        staleTime: 5000,
        gcTime: 60000,
        refetchOnWindowFocus: true,
        refetchOnMount: true,
        refetchOnReconnect: true,
        retry: 1,
      },
    },
  });
  const search = new URLSearchParams({
    depth: "call",
    runs: RUN_IDS,
    row: ROW,
  });
  render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <AuthContext.Provider value={{ user: { name: "Reviewer" } }}>
          <SnackbarProvider>
            <MemoryRouter
              initialEntries={[
                `/dashboard/develop/${DATASET}/compare/tasks?${search}`,
              ]}
            >
              {desktop ? (
                <ModalityLens
                  kind="call"
                  height={520}
                  lanes={RUNS.slice(0, 2).map((run, i) => ({
                    runId: run.run_id,
                    label: run.name,
                    value: calls[i],
                    passed: i === 0,
                  }))}
                />
              ) : (
                <TaskCompareWorkspace datasetId={DATASET} />
              )}
              <LocationProbe />
            </MemoryRouter>
          </SnackbarProvider>
        </AuthContext.Provider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  return screen.findByLabelText(
    /Call lens: play every lane/,
    {},
    { timeout: 8000 },
  );
}

afterEach(() => {
  cleanup();
  client?.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  window.localStorage.clear();
  players.length = 0;
  observed.clear();
  get.mockReset();
  enqueueSnackbar.mockReset();
});

it.each([360, 390])(
  "keeps recorded Call status, wrapping and synchronized waveform controls at %i px",
  async (width) => {
    const lens = await mount({ width });
    const jump = await within(lens).findByRole("button", {
      name: /First difference: turn/,
    });
    expect(jump.textContent.length).toBeGreaterThan(70);
    expect(getComputedStyle(jump).whiteSpace).toBe("normal");
    expect(getComputedStyle(jump).overflowWrap).toBe("anywhere");
    expect(getComputedStyle(jump.parentElement).gridTemplateColumns).toBe(
      "16px minmax(0,1fr)",
    );
    expect(getComputedStyle(lens).height).toBe("auto");
    fireEvent.click(jump);
    expect(
      new URLSearchParams(screen.getByTestId("location").textContent).get(
        "turn",
      ),
    ).toBe(jump.dataset.firstDifference);
    const play = within(lens).getByRole("button", { name: "Play all lanes" });
    await waitFor(() => expect(play).toBeEnabled());
    expect(play).toHaveClass("MuiButton-containedPrimary");
    expect(play.parentElement).not.toBe(jump.parentElement);
    expect(getComputedStyle(play).minHeight).toBe("44px");

    const runs = screen.getByRole("region", { name: "Runs" });
    const status = runs.querySelectorAll("[data-call-verdict]");
    expect([...status].map((element) => element.dataset.callVerdict)).toEqual(
      RUNS.map((run) => run.run_id),
    );
    expect(status[0]).toHaveTextContent("Passed 1/1");
    expect(status[1]).toHaveTextContent("Failed 0/1");
    expect(status[2]).toHaveTextContent("Ran · not scored");
    expect(
      getComputedStyle(within(status[0]).getByText(RUNS[0].name)).overflowWrap,
    ).toBe("anywhere");
    expect(
      within(lens).getByText(
        "Recording missing · latency reported by the provider",
      ),
    ).toBeVisible();
    expect(
      within(lens).getByText("Text only · not comparable on latency"),
    ).toBeVisible();
    expect(
      within(lens).getByText(/Ended: Provider stopped connecting.*1 m 15 s/),
    ).toBeVisible();
    expect(
      getComputedStyle(within(lens).getByText(/Long failed check 0/))
        .overflowWrap,
    ).toBe("anywhere");
    expect(within(lens).getByText("+1 more in Checks")).toBeVisible();

    const tracks = [...lens.querySelectorAll("[data-lane-audio]")];
    expect(tracks).toHaveLength(2);
    tracks.forEach((track) => {
      expect(getComputedStyle(track.parentElement).gridTemplateColumns).toBe(
        "40px minmax(0,1fr)",
      );
      expect(getComputedStyle(track).minWidth).toBe("0");
      // Simulate the local measured width, not the window, because jsdom does not lay out.
      Object.defineProperty(track, "offsetWidth", {
        configurable: true,
        value: width - 120,
      });
      vi.spyOn(track, "getBoundingClientRect").mockReturnValue({
        left: 40,
        width: width - 120,
      });
    });
    const transcript = lens.querySelector("[data-transcript-diff]");
    const waveforms = lens.querySelector('[data-audio-lanes="open"]');
    expect(getComputedStyle(transcript).maxBlockSize).toContain("360px");
    fireEvent.wheel(transcript);
    expect(waveforms).toHaveAttribute("data-audio-lanes", "open");
    act(() =>
      observed.forEach(({ element, callback }) => {
        if (tracks.includes(element)) callback([{ target: element }]);
      }),
    );
    expect(players).toHaveLength(2);
    expect(players[0].zoom).toHaveBeenLastCalledWith((width - 124) / 80);
    fireEvent.click(tracks[0], { clientX: 40 + (width - 124) / 2 });
    players.forEach(({ media }) =>
      media.forEach((medium) => expect(medium.currentTime).toBe(40)),
    );
    fireEvent.click(play);
    players.forEach((player) => expect(player.play).toHaveBeenCalled());
    fireEvent.wheel(transcript);
    fireEvent.scroll(transcript, { target: { scrollTop: 100 } });
    expect(waveforms).toHaveAttribute("data-audio-lanes", "folded");
    expect(status[1]).toBeVisible();
    const reopen = within(lens).getByRole("button", { name: "Waveforms" });
    expect(reopen).toHaveClass("MuiButton-containedPrimary");
    expect(getComputedStyle(reopen).minHeight).toBe("44px");
    Object.defineProperty(tracks[0], "offsetWidth", {
      configurable: true,
      value: width - 100,
    });
    fireEvent.click(within(lens).getByRole("button", { name: "Waveforms" }));
    expect(waveforms).toHaveAttribute("data-audio-lanes", "open");
    expect(players[0].zoom).toHaveBeenLastCalledWith((width - 104) / 80);
    // A fresh real gesture: only the explicit reopen keeps the block open.
    fireEvent.wheel(transcript);
    fireEvent.scroll(transcript, { target: { scrollTop: 120 } });
    expect(waveforms).toHaveAttribute("data-audio-lanes", "open");
    fireEvent.click(within(lens).getByRole("button", { name: "Pause" }));
    players.forEach(({ pause, destroy }) => {
      expect(pause).toHaveBeenCalled();
      expect(destroy).not.toHaveBeenCalled();
    });
    expect(lens.querySelector("[data-lane-audio]")).toBe(tracks[0]);
    expect(
      get.mock.calls
        .filter(([url]) => url.endsWith("/task-compare/"))
        .map(([, { params }]) => params),
    ).toEqual([{ row: ROW, runs: RUN_IDS }]);
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  },
);

it("keeps phone Call waveforms and statuses open when a tapped turn or turn key scrolls the transcript", async () => {
  const lens = await mount();
  const play = within(lens).getByRole("button", { name: "Play all lanes" });
  await waitFor(() => expect(play).toBeEnabled());
  const transcript = lens.querySelector("[data-transcript-diff]");
  const waveforms = lens.querySelector('[data-audio-lanes="open"]');
  const ended = within(lens).getByText(/Ended: Provider stopped connecting/);

  // A wheel that moves nothing is an incidental gesture, not a scroll.
  fireEvent.wheel(transcript);
  expect(waveforms).toHaveAttribute("data-audio-lanes", "open");

  // Tapping a turn seeks; the transcript then centres it by itself.
  const turns = within(transcript).getAllByRole("button", {
    name: /^Play from .* \(turn \d+\)$/,
  });
  const target = turns[turns.length - 1];
  const turnNo = target.getAttribute("aria-label").match(/turn (\d+)/)[1];
  fireEvent.pointerDown(target);
  fireEvent.click(target);
  expect(
    new URLSearchParams(screen.getByTestId("location").textContent).get("turn"),
  ).toBe(turnNo);
  fireEvent.scroll(transcript, { target: { scrollTop: 80 } });
  expect(waveforms).toHaveAttribute("data-audio-lanes", "open");
  expect(ended).toBeVisible();

  // Space on a focused turn activates it (or toggles play); it is not a scroll.
  fireEvent.keyDown(turns[0], { key: " " });
  fireEvent.click(turns[0]);
  fireEvent.scroll(transcript, { target: { scrollTop: 0 } });
  fireEvent.scroll(transcript, { target: { scrollTop: 40 } });
  expect(waveforms).toHaveAttribute("data-audio-lanes", "open");

  // A wheel right before a tap still does not fold on the tap's scroll.
  fireEvent.wheel(transcript);
  fireEvent.pointerDown(target);
  fireEvent.click(target);
  fireEvent.scroll(transcript, { target: { scrollTop: 90 } });
  expect(waveforms).toHaveAttribute("data-audio-lanes", "open");
  expect(ended).toBeVisible();

  // A real transcript scroll still folds to the scrub strip.
  fireEvent.touchMove(transcript);
  fireEvent.scroll(transcript, { target: { scrollTop: 140 } });
  expect(waveforms).toHaveAttribute("data-audio-lanes", "folded");
});

it("keeps the jump primary and playback disabled when no phone Call lane can play", async () => {
  const lens = await mount({ noAudio: true });
  const jump = within(lens).getByRole("button", {
    name: /First difference: turn/,
  });
  expect(getComputedStyle(jump).overflowWrap).toBe("anywhere");
  const play = within(lens).getByRole("button", { name: "Play all lanes" });
  expect(play).toBeDisabled();
  expect(play).not.toHaveClass("MuiButton-contained");
  expect(play.parentElement).not.toBe(jump.parentElement);
  fireEvent.click(jump);
  expect(
    new URLSearchParams(screen.getByTestId("location").textContent).get("turn"),
  ).toBe(jump.dataset.firstDifference);
  expect(lens.querySelector("[data-transcript-diff]")).not.toBeNull();
  expect(lens.querySelectorAll('[data-lane-state="text"]')).toHaveLength(4);
});

it("retains the no-difference transcript in text-only phone Call", async () => {
  const lens = await mount({ noAudio: true, same: true });
  const same = within(lens).getByText(
    "No difference between these calls: same tool calls and replies on every turn.",
  );
  expect(same).toBeVisible();
  expect(getComputedStyle(same).overflowWrap).toBe("anywhere");
  expect(getComputedStyle(same.parentElement).gridTemplateColumns).toBe(
    "16px minmax(0,1fr)",
  );
  expect(within(lens).getByRole("button", { name: "Play all" })).toBeDisabled();
  expect(lens.querySelector("[data-transcript-diff]")).not.toBeNull();
  expect(lens.querySelectorAll('[data-lane-state="text"]')).toHaveLength(4);
});

it("preserves the desktop answer row and label width for a non-workspace lens", async () => {
  const lens = await mount({ width: 1440, desktop: true });
  const jump = within(lens).getByRole("button", {
    name: /First difference: turn/,
  });
  const play = within(lens).getByRole("button", { name: "Play both" });
  expect(jump.parentElement).toBe(play.parentElement);
  expect(getComputedStyle(jump.parentElement).height).toBe("26px");
  expect(getComputedStyle(jump).whiteSpace).toBe("nowrap");
  expect(
    getComputedStyle(
      lens.querySelector("[data-lane-state=audio]").firstElementChild,
    ).width,
  ).toBe("220px");
  expect(getComputedStyle(lens).height).toBe("520px");
});
