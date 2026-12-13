import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { cleanup, render, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import AudioLanes from "src/sections/common/Lenses/AudioLanes";
import { createSyncClock } from "src/sections/common/Lenses/SyncClock";
import { VOICE_CALLS } from "src/test-fixtures/voice-calls";
import { palette } from "src/theme/palette";

// jsdom cannot decode audio: replace only the WaveSurfer library boundary.
vi.mock("wavesurfer-multitrack", () => ({
  default: class MultiTrack {
    constructor(tracks) {
      this.media = tracks.map(() => ({ currentTime: 0, paused: true }));
      this.wavesurfers = this.media.map((medium) => ({
        getDuration: () => 80,
        getMediaElement: () => medium,
        on: () => {},
      }));
    }
    on() {}
    play() {}
    pause() {}
    setTime() {}
    zoom() {}
    destroy() {}
  },
}));

const LONG = "Provider ended before delivering the recording to the call log";
const LANES = [
  { runId: "run-0", label: "#3 Baseline run", color: "#7857FC" },
  { runId: "run-1", label: "#6 Provider run", color: "#22AA66" },
];
const CALLS = {
  "run-0": { ...VOICE_CALLS.A, duration_ms: 2000, recording: null },
  "run-1": {
    ...VOICE_CALLS.B,
    duration_ms: 2000,
    ended_reason: LONG,
    latency_source: "provider",
    recording: null,
  },
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

[
  ["light", 1440],
  ["dark", 1440],
].forEach(([mode, width]) => {
  it(`shows the whole provider Ended line beside a desktop Call lane at ${width} in ${mode} mode`, () => {
    const theme = createTheme({ palette: palette(mode) });
    const { container } = render(
      <ThemeProvider theme={theme}>
        <AudioLanes lanes={LANES} calls={CALLS} clock={createSyncClock()} />
      </ThemeProvider>,
    );
    const lane = container.querySelector('[data-lane="run-1"]');
    const ended = within(lane).getByText(`Ended: ${LONG} · 2.0 s`);
    const style = getComputedStyle(ended);
    expect(style.whiteSpace).not.toBe("nowrap");
    expect(style.textOverflow).not.toBe("ellipsis");
    expect(style.overflowWrap).toBe("anywhere");
    // The status stays in the desktop label column, under the lane name.
    expect(ended.closest("[data-lane-label]")).not.toBeNull();
  });
});
