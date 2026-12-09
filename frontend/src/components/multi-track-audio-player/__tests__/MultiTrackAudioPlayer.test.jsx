import React from "react";
import { render, screen, waitFor, act } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi, beforeEach, afterEach } from "vitest";

// These mirror how wavesurfer-multitrack actually behaves, which is the whole
// reason the component is built the way it is:
//
//   success -> the multitrack emits "canplay", and only by then are its
//              wavesurfers constructed, so "ready" listeners can attach.
//   failure -> the multitrack emits nothing at all and `wavesurfers` stays
//              empty forever (verified in a browser), so a failing track can
//              never be observed through the library. It is observed through
//              the media element the component owns and hands to the track.
const makeWavesurfer = () => {
  const handlers = {};
  return {
    on: (event, cb) => {
      (handlers[event] ||= []).push(cb);
    },
    emit: (event, ...args) =>
      (handlers[event] || []).forEach((cb) => cb(...args)),
  };
};

const instances = [];

vi.mock("wavesurfer-multitrack", () => ({
  default: class FakeMultiTrack {
    constructor(tracks) {
      this.tracks = tracks;
      // Empty until canplay, exactly like the real one.
      this.wavesurfers = [];
      this.handlers = {};
      instances.push(this);
    }
    on(event, cb) {
      (this.handlers[event] ||= []).push(cb);
    }
    /** The tracks' media loaded, so the wavesurfers now exist and canplay
     *  fires — but nothing has finished rendering a waveform yet. */
    arrive() {
      this.wavesurfers = this.tracks.map(() => makeWavesurfer());
      (this.handlers.canplay || []).forEach((cb) => cb());
    }
    /** Drive the success path the way the library does. */
    succeed() {
      this.arrive();
      this.wavesurfers.forEach((ws) => ws.emit("ready"));
    }
    initAllAudios() {}
    destroy() {}
    play() {}
    pause() {}
    getCurrentTime() {
      return this.currentTime ?? 0;
    }
    setTime(time) {
      this.currentTime = time;
    }
  },
}));

vi.mock("src/sections/test-detail/AudioDownloadButton", () => ({
  default: () => <span data-testid="download" />,
}));

vi.mock("@iconify/react", async (importOriginal) => ({
  ...(await importOriginal()),
  Icon: () => null,
}));

vi.mock("src/sections/test-detail/common", () => ({
  getLoadingStateWithRespectiveStatus: () => ({ isCallInProgress: false }),
}));

import VoiceAudioBridge from "src/components/VoiceDetailDrawerV2/VoiceAudioBridge";
import useVoiceAudioStore, {
  VoiceAudioScope,
} from "src/components/VoiceDetailDrawerV2/voiceAudioStore";
import MultiTrackAudioPlayer from "../MultiTrackAudioPlayer";

// MediaError codes: 2 NETWORK, 3 DECODE, 4 SRC_NOT_SUPPORTED.
const SRC_NOT_SUPPORTED = 4;
const NETWORK = 2;
const DECODE = 3;

const TRACKS = [
  {
    url: "https://example.invalid/customer.wav",
    color: "#f00",
    name: "Customer Audio",
  },
  {
    url: "https://example.invalid/assistant.wav",
    color: "#00f",
    name: "Assistant Audio",
  },
];

const LOADING_COPY = /painting sound waves/i;
const UNAVAILABLE_COPY = /recording unavailable/i;
const FAILED_COPY = /audio failed to load/i;

const medias = [];
let RealAudio;

beforeEach(() => {
  instances.length = 0;
  medias.length = 0;
  RealAudio = window.Audio;
  // Capture the elements the component creates so a test can fail them.
  window.Audio = function FakeAudio() {
    const el = new RealAudio();
    medias.push(el);
    return el;
  };
});

afterEach(() => {
  window.Audio = RealAudio;
});

const failMedia = (index, code) =>
  act(() => {
    Object.defineProperty(medias[index], "error", {
      configurable: true,
      value: { code },
    });
    medias[index].dispatchEvent(new Event("error"));
  });

const latest = () => instances[instances.length - 1];

const renderPlayer = (props = {}) =>
  render(<MultiTrackAudioPlayer trackUrls={TRACKS} id="call-1" {...props} />);

describe("MultiTrackAudioPlayer loading state", () => {
  it("shows the waveform once the tracks load", async () => {
    renderPlayer();

    act(() => latest().succeed());

    await waitFor(() =>
      expect(screen.queryByText(LOADING_COPY)).not.toBeInTheDocument(),
    );
  });

  it("keeps the loader while the tracks have reported nothing", () => {
    renderPlayer();

    expect(screen.getByText(LOADING_COPY)).toBeInTheDocument();
    expect(screen.queryByText(UNAVAILABLE_COPY)).not.toBeInTheDocument();
    expect(screen.queryByText(FAILED_COPY)).not.toBeInTheDocument();
  });
});

describe("MultiTrackAudioPlayer — recording unavailable", () => {
  it("reports the recording as unavailable when the source is rejected", async () => {
    renderPlayer();

    failMedia(0, SRC_NOT_SUPPORTED);

    expect(await screen.findByText(UNAVAILABLE_COPY)).toBeInTheDocument();
    expect(screen.queryByText(LOADING_COPY)).not.toBeInTheDocument();
  });

  it("offers no retry, because a rejected source will be rejected again", async () => {
    renderPlayer();

    failMedia(0, SRC_NOT_SUPPORTED);

    await screen.findByText(UNAVAILABLE_COPY);
    expect(
      screen.queryByRole("button", { name: /^retry$/i }),
    ).not.toBeInTheDocument();
  });

  // "No recording at all" is the caller's case, not this component's: it owns
  // the "No recording found" message. Reporting a failure here would replace
  // that with the wrong one.
  it("does not claim a failure when there is no url to play", () => {
    renderPlayer({
      trackUrls: [
        { url: "", color: "#f00", name: "Customer Audio" },
        { url: "", color: "#00f", name: "Assistant Audio" },
      ],
    });

    expect(screen.queryByText(UNAVAILABLE_COPY)).not.toBeInTheDocument();
    expect(screen.queryByText(FAILED_COPY)).not.toBeInTheDocument();
    expect(instances).toHaveLength(0);
  });

  it("plays the one track that has a url", async () => {
    renderPlayer({
      trackUrls: [
        { url: "", color: "#f00", name: "Customer Audio" },
        {
          url: "https://example.invalid/assistant.wav",
          color: "#00f",
          name: "Assistant Audio",
        },
      ],
    });

    expect(instances).toHaveLength(1);
    expect(latest().tracks).toHaveLength(1);
    expect(latest().tracks[0].name).toBe("Assistant Audio");

    act(() => latest().succeed());

    await waitFor(() =>
      expect(screen.queryByText(LOADING_COPY)).not.toBeInTheDocument(),
    );
    expect(
      screen.getByRole("button", { name: /play-pause/i }),
    ).not.toBeDisabled();
  });
});

describe("MultiTrackAudioPlayer — audio failed to load", () => {
  it("reports a network drop as a load failure, not an absent recording", async () => {
    renderPlayer();

    failMedia(0, NETWORK);

    expect(await screen.findByText(FAILED_COPY)).toBeInTheDocument();
    expect(screen.queryByText(UNAVAILABLE_COPY)).not.toBeInTheDocument();
  });

  it("reports an undecodable file as a load failure", async () => {
    renderPlayer();

    failMedia(0, DECODE);

    expect(await screen.findByText(FAILED_COPY)).toBeInTheDocument();
  });

  it("offers a retry, because the recording is there to try again", async () => {
    renderPlayer();

    failMedia(0, NETWORK);

    await screen.findByText(FAILED_COPY);
    expect(
      screen.getByRole("button", { name: /^retry$/i }),
    ).toBeInTheDocument();
  });

  it("recovers when the retry succeeds", async () => {
    const user = userEvent.setup();
    renderPlayer();

    failMedia(0, NETWORK);
    await screen.findByText(FAILED_COPY);
    const before = instances.length;

    await user.click(screen.getByRole("button", { name: /^retry$/i }));
    await waitFor(() => expect(instances.length).toBeGreaterThan(before));

    act(() => latest().succeed());

    await waitFor(() =>
      expect(screen.queryByText(FAILED_COPY)).not.toBeInTheDocument(),
    );
    expect(screen.queryByText(LOADING_COPY)).not.toBeInTheDocument();
  });
});

describe("MultiTrackAudioPlayer — stale instances after teardown", () => {
  it("reports the replacement only after its own tracks are ready", async () => {
    const onInstance = vi.fn();
    const { rerender } = renderPlayer({ onInstance });
    const original = latest();
    act(() => {
      original.arrive();
      original.wavesurfers[0].emit("ready");
    });
    expect(onInstance).not.toHaveBeenCalled();

    rerender(
      <MultiTrackAudioPlayer trackUrls={[TRACKS[1]]} onInstance={onInstance} />,
    );
    const replacement = latest();
    expect(replacement).not.toBe(original);
    expect(onInstance).not.toHaveBeenCalled();
    expect(screen.getByText(LOADING_COPY)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /play-pause/i })).toBeDisabled();

    act(() => original.wavesurfers[1].emit("ready"));
    expect(onInstance).not.toHaveBeenCalled();
    expect(screen.getByText(LOADING_COPY)).toBeInTheDocument();
    act(() => replacement.arrive());
    expect(onInstance).not.toHaveBeenCalled();

    act(() => replacement.wavesurfers[0].emit("ready"));
    expect(onInstance).toHaveBeenCalledTimes(1);
    const [{ multitrack, wavesurfers }] = onInstance.mock.calls[0];
    expect(multitrack).toBe(replacement);
    expect(wavesurfers).toHaveLength(1);
    expect(wavesurfers[0]).toBe(replacement.wavesurfers[0]);
    await waitFor(() =>
      expect(screen.queryByText(LOADING_COPY)).not.toBeInTheDocument(),
    );
    expect(screen.getByRole("button", { name: /play-pause/i })).toBeEnabled();
  });

  it("reports the rebuilt player only after it loads when the track list is replaced", async () => {
    const releaseOriginal = vi.fn();
    const releaseReplacement = vi.fn();
    const onInstance = vi
      .fn()
      .mockReturnValueOnce(releaseOriginal)
      .mockReturnValueOnce(releaseReplacement);
    const { rerender } = renderPlayer({ onInstance });
    const original = latest();
    act(() => original.succeed());
    expect(onInstance).toHaveBeenCalledTimes(1);
    expect(onInstance.mock.calls[0][0].multitrack).toBe(original);

    // Same recordings in a new list, as when the theme changes.
    rerender(
      <MultiTrackAudioPlayer
        trackUrls={TRACKS.map((track) => ({ ...track }))}
        id="call-1"
        onInstance={onInstance}
      />,
    );
    const replacement = latest();
    expect(replacement).not.toBe(original);
    expect(releaseOriginal).toHaveBeenCalledTimes(1);
    expect(onInstance).toHaveBeenCalledTimes(1);
    expect(screen.getByText(LOADING_COPY)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /play-pause/i })).toBeDisabled();

    act(() => original.wavesurfers.forEach((ws) => ws.emit("ready")));
    expect(onInstance).toHaveBeenCalledTimes(1);

    act(() => replacement.succeed());
    expect(onInstance).toHaveBeenCalledTimes(2);
    expect(onInstance.mock.calls[1][0].multitrack).toBe(replacement);
    expect(releaseOriginal).toHaveBeenCalledTimes(1);
    expect(releaseReplacement).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(screen.queryByText(LOADING_COPY)).not.toBeInTheDocument(),
    );
  });

  it("reports the current player when readiness and height change together", () => {
    const onInstance = vi.fn();
    const { rerender } = renderPlayer({ onInstance });
    const original = latest();
    act(() => {
      original.arrive();
      original.wavesurfers[0].emit("ready");
    });

    act(() => {
      original.wavesurfers[1].emit("ready");
      rerender(
        <MultiTrackAudioPlayer
          trackUrls={TRACKS}
          id="call-1"
          height={80}
          onInstance={onInstance}
        />,
      );
    });
    const replacement = latest();
    expect(replacement).not.toBe(original);
    expect(onInstance).not.toHaveBeenCalled();

    act(() => replacement.succeed());
    expect(onInstance).toHaveBeenCalledTimes(1);
    const [{ multitrack, wavesurfers }] = onInstance.mock.calls[0];
    expect(multitrack).toBe(replacement);
    expect(wavesurfers).toHaveLength(TRACKS.length);
    replacement.wavesurfers.forEach((wave, i) => {
      expect(wavesurfers[i]).toBe(wave);
    });
  });

  it("ignores a stale instance that finishes loading after a rebuild", async () => {
    const { rerender } = renderPlayer({ height: 50 });
    const stale = latest();

    rerender(
      <MultiTrackAudioPlayer trackUrls={TRACKS} id="call-1" height={80} />,
    );

    act(() => stale.succeed());
    expect(screen.getByText(LOADING_COPY)).toBeInTheDocument();

    act(() => latest().succeed());
    await waitFor(() =>
      expect(screen.queryByText(LOADING_COPY)).not.toBeInTheDocument(),
    );
  });

  it("plays on the first click after replacing a playing track", async () => {
    const user = userEvent.setup();
    const { rerender } = renderPlayer();
    const original = latest();
    const playOriginal = vi.spyOn(original, "play");
    act(() => original.succeed());
    const button = screen.getByRole("button", { name: /play-pause/i });
    await user.click(button);
    expect(playOriginal).toHaveBeenCalledTimes(1);

    rerender(
      <MultiTrackAudioPlayer trackUrls={TRACKS} id="call-1" height={80} />,
    );
    const replacement = latest();
    expect(replacement).not.toBe(original);
    const play = vi.spyOn(replacement, "play");
    const pause = vi.spyOn(replacement, "pause");
    act(() => replacement.succeed());
    await user.click(button);
    expect(play).toHaveBeenCalledTimes(1);
    expect(pause).not.toHaveBeenCalled();
  });

  it("ignores ready events from wavesurfers subscribed before teardown", async () => {
    const { rerender } = renderPlayer({ height: 50 });
    const stale = latest();
    act(() => stale.arrive());

    rerender(
      <MultiTrackAudioPlayer trackUrls={TRACKS} id="call-1" height={80} />,
    );

    act(() => stale.wavesurfers.forEach((ws) => ws.emit("ready")));
    expect(screen.getByText(LOADING_COPY)).toBeInTheDocument();

    act(() => latest().succeed());
    await waitFor(() =>
      expect(screen.queryByText(LOADING_COPY)).not.toBeInTheDocument(),
    );
  });

  it("ignores the failed instance after a retry succeeds", async () => {
    const user = userEvent.setup();
    renderPlayer();
    const stale = latest();

    failMedia(0, NETWORK);
    await screen.findByText(FAILED_COPY);

    await user.click(screen.getByRole("button", { name: /^retry$/i }));
    await waitFor(() => expect(instances.length).toBeGreaterThan(1));

    act(() => stale.succeed());
    expect(screen.getByText(LOADING_COPY)).toBeInTheDocument();
    expect(screen.queryByText(FAILED_COPY)).not.toBeInTheDocument();

    act(() => latest().succeed());
    await waitFor(() =>
      expect(screen.queryByText(LOADING_COPY)).not.toBeInTheDocument(),
    );
  });
});

describe("VoiceAudioBridge transcript seeks", () => {
  const SeekButton = () => {
    const seekTo = useVoiceAudioStore((s) => s.seekTo);
    return (
      <button type="button" onClick={() => seekTo(12)}>
        Seek to row
      </button>
    );
  };

  const player = (customer, { id, mounted = true } = {}) => (
    <VoiceAudioScope>
      {mounted ? (
        <VoiceAudioBridge
          data={{ id, status: "completed", recordings: { customer } }}
        />
      ) : null}
      <SeekButton />
    </VoiceAudioScope>
  );

  it("applies a seek made during replacement when the new player is ready", async () => {
    const user = userEvent.setup();
    const { rerender } = render(player(TRACKS[0].url));
    const original = latest();
    const originalSeek = vi.spyOn(original, "setTime");
    act(() => original.succeed());
    const seek = screen.getByRole("button", { name: /seek to row/i });
    await user.click(seek);
    expect(originalSeek).toHaveBeenCalledWith(12);
    originalSeek.mockClear();

    rerender(player("https://example.invalid/replacement.wav"));
    const replacement = latest();
    expect(replacement).not.toBe(original);
    const replacementSeek = vi.spyOn(replacement, "setTime");
    await user.click(seek);
    expect(originalSeek).not.toHaveBeenCalled();
    expect(replacementSeek).not.toHaveBeenCalled();

    act(() => replacement.succeed());
    await waitFor(() => expect(replacementSeek).toHaveBeenCalledWith(12));
    expect(replacementSeek).toHaveBeenCalledTimes(1);
  });

  it("keeps a queued seek with its recording across two replacements", async () => {
    const user = userEvent.setup();
    const { rerender } = render(player(TRACKS[0].url));
    act(() => latest().succeed());

    rerender(player("https://example.invalid/replacement.wav"));
    const replacement = latest();
    const replacementSeek = vi.spyOn(replacement, "setTime");
    await user.click(screen.getByRole("button", { name: /seek to row/i }));
    expect(replacementSeek).not.toHaveBeenCalled();

    act(() => replacement.succeed());
    rerender(player("https://example.invalid/next.wav"));
    const next = latest();
    expect(next).not.toBe(replacement);
    const nextSeek = vi.spyOn(next, "setTime");
    act(() => next.succeed());
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    expect(nextSeek).not.toHaveBeenCalled();
    expect(replacementSeek).toHaveBeenCalledWith(12);
    expect(replacementSeek).toHaveBeenCalledTimes(1);
  });

  it("drops a seek queued for a call whose recording never loads once another call is shown", async () => {
    const user = userEvent.setup();
    const { rerender } = render(player(TRACKS[0].url, { id: "call-a" }));
    act(() => latest().succeed());

    rerender(player("https://example.invalid/b.wav", { id: "call-b" }));
    const failed = latest();
    const failedSeek = vi.spyOn(failed, "setTime");
    failMedia(medias.length - 1, NETWORK);
    await screen.findByText(FAILED_COPY);
    await user.click(screen.getByRole("button", { name: /seek to row/i }));
    expect(failedSeek).not.toHaveBeenCalled();

    rerender(player("https://example.invalid/c.wav", { id: "call-c" }));
    const next = latest();
    expect(next).not.toBe(failed);
    const nextSeek = vi.spyOn(next, "setTime");
    act(() => next.succeed());
    await waitFor(() =>
      expect(screen.queryByText(LOADING_COPY)).not.toBeInTheDocument(),
    );
    expect(screen.getByRole("button", { name: /play-pause/i })).toBeEnabled();
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    expect(nextSeek).not.toHaveBeenCalled();
    expect(failedSeek).not.toHaveBeenCalled();
  });

  it("applies a seek made while the bridge is unmounted once it mounts and its player is ready", async () => {
    const user = userEvent.setup();
    const { rerender } = render(player(TRACKS[0].url, { id: "call-a" }));
    const original = latest();
    const originalSeek = vi.spyOn(original, "setTime");
    act(() => original.succeed());

    rerender(player(TRACKS[0].url, { id: "call-a", mounted: false }));
    await user.click(screen.getByRole("button", { name: /seek to row/i }));
    expect(instances).toHaveLength(1);

    rerender(player(TRACKS[0].url, { id: "call-a" }));
    const remounted = latest();
    expect(remounted).not.toBe(original);
    const remountedSeek = vi.spyOn(remounted, "setTime");
    act(() => remounted.succeed());

    await waitFor(() => expect(remountedSeek).toHaveBeenCalledWith(12));
    expect(remountedSeek).toHaveBeenCalledTimes(1);
    expect(originalSeek).not.toHaveBeenCalled();
  });
});

describe("MultiTrackAudioPlayer — wavesurfer readiness", () => {
  it("reports once after every distinct track is ready", () => {
    const onInstance = vi.fn();
    renderPlayer({ onInstance });
    const current = latest();
    act(() => current.arrive());
    act(() => {
      current.wavesurfers[0].emit("ready");
      current.wavesurfers[0].emit("ready");
    });
    expect(onInstance).not.toHaveBeenCalled();

    act(() => current.wavesurfers[1].emit("ready"));
    expect(onInstance).toHaveBeenCalledTimes(1);
    act(() => current.wavesurfers[1].emit("ready"));
    expect(onInstance).toHaveBeenCalledTimes(1);
  });

  it("still shows the waveform when one track readies and none error", async () => {
    renderPlayer();

    act(() => latest().succeed());

    await waitFor(() =>
      expect(screen.queryByText(LOADING_COPY)).not.toBeInTheDocument(),
    );
    expect(screen.queryByText(FAILED_COPY)).not.toBeInTheDocument();
  });
});

describe("MultiTrackAudioPlayer failure behaviour", () => {
  it("keeps the first failure when two tracks fail for different reasons", async () => {
    renderPlayer();

    failMedia(0, SRC_NOT_SUPPORTED);
    failMedia(1, NETWORK);

    // Arrival order must not decide whether a refused source offers a retry.
    expect(await screen.findByText(UNAVAILABLE_COPY)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /^retry$/i }),
    ).not.toBeInTheDocument();
  });

  it("fails when one track errors even though the other is fine", async () => {
    const onInstance = vi.fn();
    renderPlayer({ onInstance });

    act(() => latest().arrive());
    act(() => latest().wavesurfers[0].emit("ready"));
    failMedia(1, SRC_NOT_SUPPORTED);
    act(() => latest().wavesurfers[1].emit("ready"));

    expect(await screen.findByText(UNAVAILABLE_COPY)).toBeInTheDocument();
    expect(onInstance).not.toHaveBeenCalled();
  });

  it("ignores a media error that arrives after teardown", async () => {
    const { unmount } = renderPlayer();
    const stale = medias[0];

    unmount();

    // Would warn about setting state on an unmounted component if the
    // listener were still attached.
    expect(() => {
      Object.defineProperty(stale, "error", {
        configurable: true,
        value: { code: SRC_NOT_SUPPORTED },
      });
      stale.dispatchEvent(new Event("error"));
    }).not.toThrow();
  });

  // A dead grey play button next to "Recording unavailable" is clutter: there
  // is nothing to play, and the download button already hides itself.
  it("hides the transport controls when the recording has failed", async () => {
    renderPlayer();

    failMedia(0, SRC_NOT_SUPPORTED);

    await screen.findByText(UNAVAILABLE_COPY);
    expect(
      screen.queryByRole("button", { name: /play-pause/i }),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("download")).not.toBeInTheDocument();
  });

  it("keeps the transport controls while still loading", () => {
    renderPlayer();

    expect(screen.getByRole("button", { name: /play-pause/i })).toBeDisabled();
  });

  // The real failure carries the recording URL, which can be a private one.
  it("never renders the underlying media error", async () => {
    renderPlayer();

    failMedia(0, SRC_NOT_SUPPORTED);

    await screen.findByText(UNAVAILABLE_COPY);
    expect(screen.queryByText(/example\./)).not.toBeInTheDocument();
  });

  it("hands the track the media element it owns, so a load error can be observed", () => {
    renderPlayer();

    expect(medias).toHaveLength(TRACKS.length);
    latest().tracks.forEach((track, i) => {
      expect(track.options.media).toBe(medias[i]);
    });
  });
});

describe("MultiTrackAudioPlayer — end of playback", () => {
  const setMediaState = (index, state) =>
    Object.entries(state).forEach(([key, value]) =>
      Object.defineProperty(medias[index], key, {
        configurable: true,
        value,
      }),
    );

  // The multitrack pauses a track itself just before its end, so "ended"
  // never fires; "pause" is what arrives.
  const endMedia = (index) =>
    act(() => {
      setMediaState(index, { paused: true });
      medias[index].dispatchEvent(new Event("pause"));
    });

  it("goes back to play once every track has finished", async () => {
    const user = userEvent.setup();
    renderPlayer();
    act(() => latest().succeed());
    const play = vi.spyOn(latest(), "play");
    const pause = vi.spyOn(latest(), "pause");
    const button = await screen.findByRole("button", { name: /play-pause/i });
    await waitFor(() => expect(button).toBeEnabled());

    await user.click(button);
    expect(play).toHaveBeenCalledTimes(1);
    setMediaState(0, { paused: false });
    setMediaState(1, { paused: false });

    // The shorter track ending leaves the other one playing.
    endMedia(0);
    await user.click(button);
    expect(pause).toHaveBeenCalledTimes(1);

    await user.click(button);
    expect(play).toHaveBeenCalledTimes(2);
    setMediaState(0, { paused: false });
    setMediaState(1, { paused: false });

    endMedia(0);
    endMedia(1);
    await user.click(button);
    expect(play).toHaveBeenCalledTimes(3);
    expect(pause).toHaveBeenCalledTimes(1);
  });

  it("starts over when play is pressed after the end", async () => {
    const user = userEvent.setup();
    renderPlayer();
    act(() => latest().succeed());
    const setTime = vi.spyOn(latest(), "setTime");
    const play = vi.spyOn(latest(), "play");
    const button = await screen.findByRole("button", { name: /play-pause/i });
    await waitFor(() => expect(button).toBeEnabled());
    setMediaState(0, { duration: 4 });
    setMediaState(1, { duration: 4 });

    await user.click(button);
    setMediaState(0, { paused: false });
    setMediaState(1, { paused: false });
    // Where the multitrack leaves the cursor when it stops a track itself.
    latest().currentTime = 3.93;
    endMedia(0);
    endMedia(1);

    await user.click(button);
    expect(setTime).toHaveBeenCalledWith(0);
    expect(play).toHaveBeenCalledTimes(2);
  });

  it("resumes where it was after a pause mid-way", async () => {
    const user = userEvent.setup();
    renderPlayer();
    act(() => latest().succeed());
    const setTime = vi.spyOn(latest(), "setTime");
    const button = await screen.findByRole("button", { name: /play-pause/i });
    await waitFor(() => expect(button).toBeEnabled());
    setMediaState(0, { duration: 4 });
    setMediaState(1, { duration: 4 });

    await user.click(button);
    latest().currentTime = 1.5;
    await user.click(button);
    await user.click(button);
    expect(setTime).not.toHaveBeenCalled();
  });
});
