import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, userEvent, waitFor } from "src/utils/test-utils";

const playback = vi.hoisted(() => ({ plays: 0, players: [] }));

const interruptedPlay = vi.hoisted(() => () => {
  playback.plays += 1;
  return Promise.reject(
    Object.assign(new Error("Interrupted by a call to pause."), {
      name: "AbortError",
    }),
  );
});

vi.mock("wavesurfer.js", () => ({
  default: {
    create: () => {
      const handlers = {};
      const on = (event, handler) => {
        (handlers[event] ||= []).push(handler);
      };
      const player = {
        on,
        once: on,
        un: () => {},
        unAll: () => {},
        emit: (event) => (handlers[event] || []).forEach((run) => run()),
        load: () => {},
        destroy: () => {},
        play: interruptedPlay,
        pause: () => {},
        seekTo: () => {},
        setVolume: () => {},
        getCurrentTime: () => 0,
        getDuration: () => 10,
      };
      playback.players.push(player);
      return player;
    },
  },
}));

vi.mock("react-player", async () => {
  const { forwardRef, useImperativeHandle } = await import("react");
  return {
    default: forwardRef(function FakeReactPlayer(_, ref) {
      useImperativeHandle(ref, () => ({
        play: interruptedPlay,
        pause: () => {},
        currentTime: 0,
      }));
      return null;
    }),
  };
});

vi.mock("media-chrome/react", () => ({
  MediaController: "div",
  MediaControlBar: "div",
  MediaTimeRange: "div",
  MediaPlayButton: "div",
  MediaMuteButton: "div",
  MediaTimeDisplay: "div",
}));

vi.mock("src/sections/agents/helper", async (importOriginal) => ({
  ...(await importOriginal()),
  useVoiceCallDetail: () => ({
    data: {
      recording_url: "https://example.test/call.wav",
      duration_seconds: 30,
    },
    isLoading: false,
  }),
}));

import { AudioPlaybackProvider } from "src/components/custom-audio/context-provider/AudioPlaybackContext";
import CustomAudioPlayer from "src/components/custom-audio/CustomAudioPlayer";
import TestAudioPlayer from "src/components/custom-audio/TestAudioPlayer";
import CustomVideoPlayer from "src/components/VideoPlayer/CustomVideoPlayer";
import VoiceEvalPanel from "src/pages/dashboard/error-feed/components/VoiceEvalPanel";

const AUDIO = { url: "https://example.test/call.wav" };
const unhandled = vi.fn();

const settle = () =>
  act(
    () =>
      new Promise((resolve) => {
        setTimeout(resolve, 0);
      }),
  );

beforeEach(() => {
  playback.plays = 0;
  playback.players.length = 0;
  unhandled.mockClear();
  globalThis.process.on("unhandledRejection", unhandled);
});

afterEach(() => {
  globalThis.process.off("unhandledRejection", unhandled);
  vi.unstubAllGlobals();
});

describe("a play that a pause cuts short", () => {
  it("is ignored by the audio player", async () => {
    const user = userEvent.setup();
    render(
      <AudioPlaybackProvider>
        <CustomAudioPlayer audioData={AUDIO} />
      </AudioPlaybackProvider>,
    );
    await waitFor(() => expect(playback.players).toHaveLength(1));
    act(() => playback.players[0].emit("ready"));

    await user.click(screen.getByRole("button", { name: "play-pause" }));
    await user.click(screen.getByRole("button", { name: "play-pause" }));
    await settle();

    expect(playback.plays).toBeGreaterThan(0);
    expect(unhandled).not.toHaveBeenCalled();
  });

  it("is ignored by the player that loads on its first play", async () => {
    const user = userEvent.setup();
    render(
      <AudioPlaybackProvider>
        <TestAudioPlayer audioData={AUDIO} />
      </AudioPlaybackProvider>,
    );
    await user.click(screen.getByRole("button", { name: "play-pause" }));
    await waitFor(() => expect(playback.players).toHaveLength(1));
    act(() => playback.players[0].emit("ready"));
    await user.click(screen.getByRole("button", { name: "play-pause" }));
    await settle();

    expect(playback.plays).toBeGreaterThan(0);
    expect(unhandled).not.toHaveBeenCalled();
  });

  it("is ignored by the video player", async () => {
    const user = userEvent.setup();
    render(<CustomVideoPlayer videoSrc="https://example.test/clip.mp4" />);
    await user.click(screen.getByText("No thumbnail available"));
    await waitFor(() => expect(playback.plays).toBe(1));
    await settle();

    expect(unhandled).not.toHaveBeenCalled();
  });

  it("is ignored by the failing call's player", async () => {
    vi.stubGlobal(
      "Audio",
      class FakeAudio {
        currentTime = 0;

        duration = Number.NaN;

        addEventListener() {}

        removeEventListener() {}

        pause() {}

        play() {
          return interruptedPlay();
        }
      },
    );
    const user = userEvent.setup();
    render(<VoiceEvalPanel trace={{ id: "call-1" }} projectId="project-1" />);
    const playButton = screen
      .getAllByRole("button")
      .find((button) => !button.textContent.trim());
    await user.click(playButton);
    await settle();

    expect(playback.plays).toBe(1);
    expect(unhandled).not.toHaveBeenCalled();
  });
});
