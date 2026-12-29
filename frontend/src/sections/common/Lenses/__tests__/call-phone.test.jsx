import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import AudioLanes from "src/sections/common/Lenses/AudioLanes";
// Loaded up front so ModalityLens's lazy CallLens resolves from the module cache.
import "src/sections/common/Lenses/CallLens";
import ModalityLens from "src/sections/common/Lenses/ModalityLens";
import { createSyncClock } from "src/sections/common/Lenses/SyncClock";
import { VOICE_CALLS } from "src/test-fixtures/voice-calls";
import { palette } from "src/theme/palette";

const { players } = vi.hoisted(() => ({ players: [] }));
// jsdom cannot decode audio: keep the real player, SyncClock and AudioLanes,
// and replace only the WaveSurfer library boundary.
vi.mock("wavesurfer-multitrack", () => ({
  default: class MultiTrack {
    constructor(tracks) {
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
      this.play = vi.fn();
      this.pause = vi.fn();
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

const theme = createTheme({ palette: palette("light") });
const observed = new Set();
const LONG =
  "Provider stopped connecting to the inbound support queue after the transfer";
const recorded = (i) => ({
  ...VOICE_CALLS.A,
  call_id: `phone-${i}`,
  duration_ms: 80000,
  recording: {
    caller: { url: `data:audio/wav,caller-${i}` },
    agent: { url: `data:audio/wav,agent-${i}` },
  },
});
const LANES = [
  "First recorded run with a long customer support configuration name",
  "Second recorded run with a long customer support configuration name",
  "Text-only run with a long customer support configuration name",
  "Provider run with a long customer support configuration name",
].map((label, i) => ({ runId: `run-${i}`, label, color: "#7857FC" }));
const CALLS = {
  "run-0": recorded(0),
  "run-1": recorded(1),
  "run-2": { ...VOICE_CALLS.A, depth: "text_only", recording: null },
  "run-3": {
    ...VOICE_CALLS.B,
    duration_ms: 75000,
    ended_reason: LONG,
    latency_source: "provider",
    recording: null,
  },
};

function stubResizeObserver() {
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
}

const resize = (element) =>
  act(() =>
    observed.forEach(({ element: el, callback }) => {
      if (el === element) callback([{ target: el }]);
    }),
  );

function renderWithTheme(node) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>{node}</QueryClientProvider>
    </ThemeProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  players.length = 0;
  observed.clear();
});

it("re-fits a waveform whose first zoom failed at the same measured width", async () => {
  stubResizeObserver();
  const clock = createSyncClock();
  const { container } = renderWithTheme(
    <AudioLanes
      lanes={LANES.slice(0, 1)}
      calls={{ "run-0": CALLS["run-0"] }}
      clock={clock}
    />,
  );
  await vi.waitFor(() => expect(players).toHaveLength(1));
  const track = container.querySelector("[data-lane-audio]");
  // FitZoom observes the lane's own box once every track is ready.
  await vi.waitFor(() =>
    expect([...observed].some(({ element }) => element === track)).toBe(true),
  );
  expect(clock.ready("run-0")).toBe(true);
  players[0].zoom.mockImplementationOnce(() => {
    throw new Error("not ready");
  });
  // The local box, not the viewport, is the FitZoom source.
  Object.defineProperty(track, "offsetWidth", {
    configurable: true,
    value: 244,
  });
  resize(track);
  resize(track);
  expect(players[0].zoom).toHaveBeenCalledTimes(2);
  expect(players[0].zoom).toHaveBeenLastCalledWith(240 / 80);
  resize(track);
  // A fit that succeeded at this width is not repeated.
  expect(players[0].zoom).toHaveBeenCalledTimes(2);
});

it("lays out phone Call lanes as full-width name, Ended line, notices and a 40px track row", async () => {
  stubResizeObserver();
  const clock = createSyncClock();
  const { container } = renderWithTheme(
    <AudioLanes
      phone
      lanes={[...LANES, { runId: "run-4", label: "Loading run" }]}
      calls={{ ...CALLS, "run-4": null }}
      clock={clock}
      passedByRun={{ "run-0": true, "run-1": false }}
    />,
  );
  await vi.waitFor(() => expect(players).toHaveLength(2));
  const blocks = [...container.querySelectorAll("[data-lane]")];
  expect(blocks.map((b) => b.dataset.lane)).toEqual([
    "run-0",
    "run-1",
    "run-2",
    "run-3",
    "run-4",
  ]);
  // Names and Ended lines are full text that wraps, never an ellipsis.
  LANES.forEach((lane, i) => {
    const name = within(blocks[i]).getByText(lane.label);
    expect(getComputedStyle(name).overflowWrap).toBe("anywhere");
    expect(getComputedStyle(name).textOverflow).not.toBe("ellipsis");
    expect(getComputedStyle(name).whiteSpace).not.toBe("nowrap");
  });
  expect(
    within(blocks[0]).getByText("Ended: resolved · 1 m 20 s"),
  ).toBeVisible();
  expect(
    within(blocks[1]).getByText("Ended: not resolved · 1 m 20 s"),
  ).toBeVisible();
  const ended = within(blocks[3]).getByText(`Ended: ${LONG} · 1 m 15 s`);
  expect(getComputedStyle(ended).overflowWrap).toBe("anywhere");
  expect(getComputedStyle(ended).whiteSpace).not.toBe("nowrap");

  // Notices: full width, auto height, no blank 40px track column.
  const textOnly = within(blocks[2]).getByText(
    "Text only · not comparable on latency",
  );
  const missing = within(blocks[3]).getByText(
    "Recording missing · latency reported by the provider",
  );
  [textOnly, missing].forEach((notice) => {
    expect(getComputedStyle(notice).whiteSpace).not.toBe("nowrap");
    expect(getComputedStyle(notice).overflowWrap).toBe("anywhere");
    const row = notice.parentElement;
    expect(getComputedStyle(row).height).toBe("auto");
    expect(row.parentElement).toBe(notice.closest("[data-lane]"));
  });
  expect(blocks[2].querySelector("[data-lane-audio]")).toBeNull();
  expect(blocks[3].querySelector("[data-lane-audio]")).toBeNull();

  // Loading: a width-bounded skeleton and no invented status.
  expect(blocks[4].querySelector(".MuiSkeleton-root")).not.toBeNull();
  expect(blocks[4]).not.toHaveTextContent(/Ended|Text only|Recording missing/);

  // Recorded-only playback row: 40px labels + a full-width track.
  [blocks[0], blocks[1]].forEach((block) => {
    const track = block.querySelector("[data-lane-audio]");
    const row = track.parentElement;
    expect(getComputedStyle(row).display).toBe("grid");
    expect(getComputedStyle(row).gridTemplateColumns).toBe(
      "40px minmax(0,1fr)",
    );
    expect(getComputedStyle(row).gap).toBe("8px");
    expect(getComputedStyle(track).minWidth).toBe("0");
    expect(getComputedStyle(track).height).toBe("94px");
    const labels = row.querySelector("[data-track-labels]").children;
    expect([...labels].map((l) => l.textContent)).toEqual(["Caller", "Agent"]);
    [...labels].forEach((l) => expect(getComputedStyle(l).height).toBe("44px"));
    // No desktop 220px label column on the phone path.
    expect(block.querySelector("[data-lane-label]")).toBeNull();
  });
});

it("forwards the phone Call opt-in from ModalityLens and keeps loading in the text column", async () => {
  stubResizeObserver();
  const lanes = LANES.slice(0, 2).map((lane) => ({ ...lane, value: null }));
  renderWithTheme(<ModalityLens kind="call" phoneCall loading lanes={lanes} />);
  const lens = await screen.findByLabelText(
    /Call lens: play every lane/,
    {},
    { timeout: 15000 },
  );
  expect(getComputedStyle(lens).height).toBe("auto");
  const answer = lens.firstElementChild;
  expect(getComputedStyle(answer).gridTemplateColumns).toBe(
    "16px minmax(0,1fr)",
  );
  const skeleton = answer.querySelector(".MuiSkeleton-root");
  expect(skeleton).not.toBeNull();
  expect(skeleton.parentElement).toBe(answer);
  expect(getComputedStyle(skeleton).width).toBe("100%");
  expect(lens).not.toHaveTextContent(/Ended:|Text only|Recording missing/);
  cleanup();

  // Other callers keep the measured desktop lens.
  renderWithTheme(<ModalityLens kind="call" loading lanes={lanes} />);
  const desktop = await screen.findByLabelText(
    /Call lens: play every lane/,
    {},
    { timeout: 15000 },
  );
  expect(getComputedStyle(desktop).height).toBe("360px");
  expect(getComputedStyle(desktop.firstElementChild).height).toBe("26px");
}, 40000);
