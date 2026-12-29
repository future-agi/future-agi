import React, { useEffect } from "react";
import { render, screen, waitFor, act } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi, beforeEach, afterEach } from "vitest";
import { ThemeProvider, alpha, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { darkenColor } from "src/utils/utils";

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

// The voice drawer's audio bridge reaches this player through
// AudioPlayerCustom. Of that module's imports only the call-status helper is
// used on the way, and the single-track bar is never rendered here.
vi.mock("src/sections/test-detail/common", () => ({
  getLoadingStateWithRespectiveStatus: () => ({
    isCallInProgress: false,
    message: null,
  }),
}));

vi.mock("src/components/custom-audio/CustomAudioPlayer", () => ({
  default: () => null,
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
    url: "https://example.test/customer.wav",
    color: "#f00",
    name: "Customer Audio",
  },
  {
    url: "https://example.test/assistant.wav",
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
    // jsdom implements no playback; teardown pauses and reloads each element.
    el.pause = vi.fn();
    el.load = vi.fn();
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
          url: "https://example.test/assistant.wav",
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
  const playButton = () => screen.getByRole("button", { name: /play-pause/i });

  it("reports the replacement only after its own tracks are ready", () => {
    const onInstance = vi.fn();
    const { rerender } = renderPlayer({ onInstance });
    const original = latest();
    act(() => original.arrive());
    act(() => original.wavesurfers[0].emit("ready"));

    // One of two tracks is ready, and the new list has exactly one track.
    rerender(
      <MultiTrackAudioPlayer
        trackUrls={[TRACKS[1]]}
        id="call-1"
        onInstance={onInstance}
      />,
    );
    const replacement = latest();
    expect(replacement).not.toBe(original);
    expect(onInstance).not.toHaveBeenCalled();
    expect(screen.getByText(LOADING_COPY)).toBeInTheDocument();
    expect(playButton()).toBeDisabled();

    act(() => original.wavesurfers[1].emit("ready"));
    act(() => replacement.arrive());
    expect(onInstance).not.toHaveBeenCalled();
    expect(screen.getByText(LOADING_COPY)).toBeInTheDocument();
    expect(playButton()).toBeDisabled();

    act(() => replacement.wavesurfers[0].emit("ready"));
    expect(onInstance).toHaveBeenCalledTimes(1);
    const [{ multitrack, wavesurfers }] = onInstance.mock.calls[0];
    expect(multitrack).toBe(replacement);
    expect(wavesurfers).toHaveLength(1);
    expect(wavesurfers[0]).toBe(replacement.wavesurfers[0]);
    expect(screen.queryByText(LOADING_COPY)).not.toBeInTheDocument();
    expect(playButton()).toBeEnabled();
  });

  it("reports the current player when readiness and height change together", () => {
    const onInstance = vi.fn();
    const { rerender } = renderPlayer({ onInstance });
    const original = latest();
    act(() => original.arrive());
    act(() => original.wavesurfers[0].emit("ready"));

    // The last track's ready and a new height land in the same update.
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
    expect(screen.getByText(LOADING_COPY)).toBeInTheDocument();

    act(() => replacement.succeed());
    expect(onInstance).toHaveBeenCalledTimes(1);
    const [{ multitrack, wavesurfers }] = onInstance.mock.calls[0];
    expect(multitrack).toBe(replacement);
    expect(wavesurfers).toHaveLength(TRACKS.length);
    wavesurfers.forEach((wave, index) => {
      expect(wave).toBe(replacement.wavesurfers[index]);
    });
  });

  it("plays on the first click after replacing a playing track", async () => {
    const user = userEvent.setup();
    const { rerender } = renderPlayer();
    const original = latest();
    const playOriginal = vi.spyOn(original, "play");
    act(() => original.succeed());
    await user.click(playButton());
    expect(playOriginal).toHaveBeenCalledTimes(1);

    rerender(
      <MultiTrackAudioPlayer trackUrls={TRACKS} id="call-1" height={80} />,
    );
    const replacement = latest();
    expect(replacement).not.toBe(original);
    const play = vi.spyOn(replacement, "play");
    const pause = vi.spyOn(replacement, "pause");
    act(() => replacement.succeed());

    await user.click(playButton());
    expect(play).toHaveBeenCalledTimes(1);
    expect(pause).not.toHaveBeenCalled();
  });

  it("lets the subscriber release each reported player before it is destroyed", () => {
    const steps = [];
    const nameOf = (multitrack) => `player ${instances.indexOf(multitrack)}`;
    // Each report hands back a release function.
    const onInstance = vi.fn(({ multitrack }) => () => {
      steps.push(`release ${nameOf(multitrack)}`);
    });
    const recordDestroy = (multitrack) =>
      vi.spyOn(multitrack, "destroy").mockImplementation(() => {
        steps.push(`destroy ${nameOf(multitrack)}`);
      });

    const { rerender, unmount } = renderPlayer({ onInstance });
    const original = latest();
    recordDestroy(original);
    act(() => original.succeed());
    expect(onInstance).toHaveBeenCalledTimes(1);
    expect(steps).toEqual([]);

    // The same recordings in a new list, as a theme change hands over.
    rerender(
      <MultiTrackAudioPlayer
        trackUrls={TRACKS.map((track) => ({ ...track }))}
        id="call-1"
        onInstance={onInstance}
      />,
    );
    const replacement = latest();
    expect(replacement).not.toBe(original);
    recordDestroy(replacement);
    expect(steps).toEqual(["release player 0", "destroy player 0"]);
    expect(onInstance).toHaveBeenCalledTimes(1);

    act(() => replacement.succeed());
    expect(onInstance).toHaveBeenCalledTimes(2);
    expect(onInstance.mock.calls[1][0].multitrack).toBe(replacement);

    unmount();
    expect(steps).toEqual([
      "release player 0",
      "destroy player 0",
      "release player 1",
      "destroy player 1",
    ]);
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

  // The two ways a player is torn down: rebuilt in place, which starts one
  // replacement player, or unmounted, which starts none.
  const TEAR_DOWNS = [
    [
      "rebuilt",
      ({ rerender }) =>
        rerender(
          <MultiTrackAudioPlayer trackUrls={TRACKS} id="call-1" height={80} />,
        ),
      1,
    ],
    ["unmounted", ({ unmount }) => unmount(), 0],
  ];

  it.each(TEAR_DOWNS)(
    "stops every media element it owns when the player is %s",
    (_, tearDown, replacements) => {
      const view = renderPlayer();
      const owned = [...medias];
      const sourceAtReload = new Map();
      owned.forEach((media, index) => {
        // The multitrack points each element at its recording.
        media.setAttribute("src", TRACKS[index].url);
        media.load.mockImplementation(() => {
          sourceAtReload.set(media, media.getAttribute("src"));
        });
      });

      tearDown(view);

      owned.forEach((media) => {
        expect(media.pause).toHaveBeenCalledTimes(1);
        expect(media.load).toHaveBeenCalledTimes(1);
        // Reloaded with no source, which is what drops the request.
        expect(sourceAtReload.get(media)).toBeNull();
        expect(media.hasAttribute("src")).toBe(false);
      });
      // A replacement's own elements are left playing and loading.
      const replacementMedias = medias.slice(owned.length);
      expect(replacementMedias).toHaveLength(replacements * TRACKS.length);
      replacementMedias.forEach((media) => {
        expect(media.pause).not.toHaveBeenCalled();
        expect(media.load).not.toHaveBeenCalled();
      });
    },
  );

  it.each(TEAR_DOWNS)(
    "destroys a player whose load finishes after it is %s",
    (_, tearDown, replacements) => {
      const view = renderPlayer();
      const stale = latest();
      // How many wavesurfers each destroy() reaches.
      const reached = [];
      vi.spyOn(stale, "destroy").mockImplementation(() => {
        reached.push(stale.wavesurfers.length);
      });

      tearDown(view);
      expect(reached).toEqual([0]);
      const others = instances.filter((instance) => instance !== stale);
      expect(others).toHaveLength(replacements);
      others.forEach((instance) => vi.spyOn(instance, "destroy"));

      // The library's load cannot be cancelled: it still builds the
      // wavesurfers and reports canplay after teardown.
      act(() => stale.arrive());
      expect(reached).toEqual([0, TRACKS.length]);
      // Any replacement is left to finish its own load.
      others.forEach((instance) =>
        expect(instance.destroy).not.toHaveBeenCalled(),
      );
    },
  );
});

describe("MultiTrackAudioPlayer — wavesurfer readiness", () => {
  it("reports once after every distinct track is ready", () => {
    const onInstance = vi.fn();
    renderPlayer({ onInstance });
    const current = latest();
    act(() => current.arrive());

    // The same track twice is still one of two.
    act(() => {
      current.wavesurfers[0].emit("ready");
      current.wavesurfers[0].emit("ready");
    });
    expect(onInstance).not.toHaveBeenCalled();
    expect(screen.getByText(LOADING_COPY)).toBeInTheDocument();

    act(() => current.wavesurfers[1].emit("ready"));
    expect(onInstance).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(LOADING_COPY)).not.toBeInTheDocument();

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
    // The failed track's waveform can still finish; the player stays failed
    // and is never handed up.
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
    expect(screen.queryByText(/example\.test/)).not.toBeInTheDocument();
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

  it("ignores plays a pause cut short on every track", async () => {
    const user = userEvent.setup();
    const unhandled = vi.fn();
    let plays = 0;
    const elementPrototype = window.HTMLMediaElement.prototype;
    const realPlay = elementPrototype.play;
    elementPrototype.play = () => {
      plays += 1;
      return Promise.reject(
        Object.assign(
          new Error("The play() request was interrupted by a call to pause."),
          { name: "AbortError" },
        ),
      );
    };
    globalThis.process.on("unhandledRejection", unhandled);
    try {
      renderPlayer();
      act(() => latest().succeed());
      const multitrack = latest();
      multitrack.play = () =>
        multitrack.tracks.forEach(({ options }) => {
          options.media.play();
        });
      const button = await screen.findByRole("button", { name: /play-pause/i });
      await waitFor(() => expect(button).toBeEnabled());

      await user.click(button);
      await user.click(button);
      await user.click(button);
      await new Promise((resolve) => setTimeout(resolve, 0));

      expect(plays).toBe(2 * medias.length);
      expect(unhandled).not.toHaveBeenCalled();
    } finally {
      elementPrototype.play = realPlay;
      globalThis.process.off("unhandledRejection", unhandled);
    }
  });

  it("ignores AbortError on owned media play and rethrows other play errors", async () => {
    const abortError = Object.assign(
      new Error("The play() request was interrupted by a call to pause."),
      { name: "AbortError" },
    );
    const otherError = Object.assign(new Error("Playback blocked"), {
      name: "NotAllowedError",
    });
    const playSpy = vi
      .spyOn(window.HTMLMediaElement.prototype, "play")
      .mockRejectedValueOnce(abortError)
      .mockRejectedValueOnce(otherError);
    try {
      renderPlayer();
      await expect(medias[0].play()).resolves.toBeUndefined();
      await expect(medias[0].play()).rejects.toBe(otherError);
    } finally {
      playSpy.mockRestore();
    }
  });
});

describe("MultiTrackAudioPlayer — dark mode waveform colors", () => {
  it("uses alpha-softened waveColor and bright progressColor on dark surfaces", () => {
    const darkTheme = createTheme({ palette: palette("dark") });
    const trackColor = darkTheme.palette.status.info.fg;
    render(
      <ThemeProvider theme={darkTheme}>
        <MultiTrackAudioPlayer
          id="call-dark"
          trackUrls={[
            {
              url: "https://example.test/customer.wav",
              color: trackColor,
              name: "Customer Audio",
            },
            {
              url: "https://example.test/assistant.wav",
              name: "Assistant Audio",
            },
          ]}
        />
      </ThemeProvider>,
    );

    const [coloredTrack, fallbackTrack] = latest().tracks;
    expect(coloredTrack.options.waveColor).toBe(alpha(trackColor, 0.42));
    expect(coloredTrack.options.progressColor).toBe(trackColor);
    expect(fallbackTrack.options.waveColor).toBe(
      alpha(darkTheme.palette.text.secondary, 0.42),
    );
    expect(fallbackTrack.options.progressColor).toBe(
      darkTheme.palette.text.secondary,
    );
  });

  it("preserves origin light-mode waveform colors for existing callers", () => {
    const lightTheme = createTheme({ palette: palette("light") });
    render(
      <ThemeProvider theme={lightTheme}>
        <MultiTrackAudioPlayer
          id="call-light"
          trackUrls={[
            {
              url: "https://example.test/customer.wav",
              color: "#f00",
              name: "Customer Audio",
            },
            {
              url: "https://example.test/assistant.wav",
              name: "Assistant Audio",
            },
          ]}
        />
      </ThemeProvider>,
    );

    const [coloredTrack, fallbackTrack] = latest().tracks;
    expect(coloredTrack.options.waveColor).toBe("#f00");
    expect(coloredTrack.options.progressColor).toBe(
      darkenColor("#f00", 0.5, 0.5),
    );
    expect(fallbackTrack.options.waveColor).toBe("#94A3B8");
    expect(fallbackTrack.options.progressColor).toBe(
      darkenColor("#94A3B8", 0.5, 0.5),
    );
  });
});

describe("VoiceAudioBridge — transcript seeks", () => {
  const ROW_TIME = 12;
  const CALL_A = { id: "call-a", url: "https://example.test/call-a.wav" };
  const CALL_B = { id: "call-b", url: "https://example.test/call-b.wav" };
  const CALL_C = { id: "call-c", url: "https://example.test/call-c.wav" };

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  // A transcript row that seeks the recording, as the transcript view does.
  const TranscriptRow = () => {
    const seekTo = useVoiceAudioStore((s) => s.seekTo);
    return (
      <button type="button" onClick={() => seekTo(ROW_TIME)}>
        Transcript row
      </button>
    );
  };

  // A call's recording and its transcript, sharing one store. With
  // `recording: false` the row stays and the recording is not mounted, as
  // while another tab is open.
  const drawer = (call, { recording = true } = {}) => (
    <VoiceAudioScope>
      {recording && (
        <VoiceAudioBridge
          data={{
            id: call.id,
            status: "completed",
            recordings: { customer: call.url },
          }}
        />
      )}
      <TranscriptRow />
    </VoiceAudioScope>
  );

  const clickRow = (user) =>
    user.click(screen.getByRole("button", { name: /transcript row/i }));

  it("applies a seek made during replacement once the new player is ready", async () => {
    const user = userEvent.setup();
    const { rerender } = render(drawer(CALL_A));
    const original = latest();
    act(() => original.succeed());
    const originalSeek = vi.spyOn(original, "setTime");

    // The same call with a new recording, so the player is rebuilt.
    rerender(drawer({ ...CALL_A, url: "https://example.test/call-a-2.wav" }));
    const replacement = latest();
    expect(replacement).not.toBe(original);
    const replacementSeek = vi.spyOn(replacement, "setTime");

    await clickRow(user);
    expect(originalSeek).not.toHaveBeenCalled();
    expect(replacementSeek).not.toHaveBeenCalled();

    act(() => replacement.succeed());
    expect(replacementSeek).toHaveBeenCalledTimes(1);
    expect(replacementSeek).toHaveBeenCalledWith(ROW_TIME);
    expect(originalSeek).not.toHaveBeenCalled();
  });

  it.each([
    ["fails", () => failMedia(medias.length - 1, NETWORK)],
    ["is still loading", () => {}],
  ])(
    "does not apply a seek queued while a call's recording %s to the next call",
    async (_, stall) => {
      const user = userEvent.setup();
      const { rerender } = render(drawer(CALL_A));
      const callA = latest();
      act(() => callA.succeed());
      const callASeek = vi.spyOn(callA, "setTime");

      // The drawer moves on to the next call in place.
      rerender(drawer(CALL_B));
      const callB = latest();
      const callBSeek = vi.spyOn(callB, "setTime");
      stall();
      await clickRow(user);

      rerender(drawer(CALL_C));
      const callC = latest();
      expect(callC).not.toBe(callB);
      const callCSeek = vi.spyOn(callC, "setTime");
      act(() => callC.succeed());

      expect(
        screen.getByRole("button", { name: /play-pause/i }),
      ).toBeEnabled();
      expect(callCSeek).not.toHaveBeenCalled();
      expect(callBSeek).not.toHaveBeenCalled();
      expect(callASeek).not.toHaveBeenCalled();
    },
  );

  it("applies a seek made while the recording is not mounted once its player is ready", async () => {
    const user = userEvent.setup();
    const { rerender } = render(drawer(CALL_A));
    const first = latest();
    act(() => first.succeed());
    const firstSeek = vi.spyOn(first, "setTime");

    // On another tab the recording unmounts and the row seeks.
    rerender(drawer(CALL_A, { recording: false }));
    await clickRow(user);
    expect(firstSeek).not.toHaveBeenCalled();

    rerender(drawer(CALL_A));
    const remounted = latest();
    expect(remounted).not.toBe(first);
    const remountedSeek = vi.spyOn(remounted, "setTime");
    act(() => remounted.succeed());

    expect(remountedSeek).toHaveBeenCalledTimes(1);
    expect(remountedSeek).toHaveBeenCalledWith(ROW_TIME);
    expect(firstSeek).not.toHaveBeenCalled();
  });

  it("keeps a seek queued while a call loads for that call when its recording remounts", async () => {
    const user = userEvent.setup();
    const { rerender } = render(drawer(CALL_B));
    const loading = latest();
    const loadingSeek = vi.spyOn(loading, "setTime");
    await clickRow(user);

    rerender(drawer(CALL_B, { recording: false }));
    rerender(drawer(CALL_B));
    const remounted = latest();
    expect(remounted).not.toBe(loading);
    const remountedSeek = vi.spyOn(remounted, "setTime");
    act(() => remounted.succeed());

    expect(remountedSeek).toHaveBeenCalledTimes(1);
    expect(remountedSeek).toHaveBeenCalledWith(ROW_TIME);
    expect(loadingSeek).not.toHaveBeenCalled();
  });

  it("drops a seek queued while a call loads when the drawer closes and reopens on the same call", async () => {
    const user = userEvent.setup();
    const DrawerHost = () => {
      const clearPendingSeek = useVoiceAudioStore((s) => s.clearPendingSeek);
      useEffect(() => () => clearPendingSeek(), [clearPendingSeek]);
      return (
        <>
          <VoiceAudioBridge
            data={{
              id: CALL_A.id,
              status: "completed",
              recordings: { customer: CALL_A.url },
            }}
          />
          <TranscriptRow />
        </>
      );
    };

    const { rerender } = render(
      <VoiceAudioScope>
        <DrawerHost />
      </VoiceAudioScope>,
    );
    const loading = latest();
    const loadingSeek = vi.spyOn(loading, "setTime");
    await clickRow(user);

    // Close the drawer (unmounts host and bridge), then reopen on the same call.
    rerender(<VoiceAudioScope />);
    rerender(
      <VoiceAudioScope>
        <DrawerHost />
      </VoiceAudioScope>,
    );

    const reopened = latest();
    expect(reopened).not.toBe(loading);
    const reopenedSeek = vi.spyOn(reopened, "setTime");
    act(() => reopened.succeed());

    expect(reopenedSeek).not.toHaveBeenCalled();
    expect(loadingSeek).not.toHaveBeenCalled();
  });

  it("does not apply a seek queued while one call loads after the recording remounts on another call", async () => {
    const user = userEvent.setup();
    const { rerender } = render(drawer(CALL_B));
    const loading = latest();
    const loadingSeek = vi.spyOn(loading, "setTime");
    await clickRow(user);

    // The drawer unmounts the recording while the next call's detail loads.
    rerender(drawer(CALL_B, { recording: false }));
    rerender(drawer(CALL_C));
    const callC = latest();
    expect(callC).not.toBe(loading);
    const callCSeek = vi.spyOn(callC, "setTime");
    act(() => callC.succeed());

    expect(callCSeek).not.toHaveBeenCalled();
    expect(loadingSeek).not.toHaveBeenCalled();
  });

  it("runs a queued seek with the recording's duration known", async () => {
    const user = userEvent.setup();
    const { rerender } = render(drawer(CALL_A, { recording: false }));
    await clickRow(user);

    rerender(drawer(CALL_A));
    const player = latest();
    // A player that can only seek by progress, which needs the duration.
    player.setTime = undefined;
    player.seekTo = vi.fn();
    act(() => player.arrive());
    player.wavesurfers[0].getDuration = () => 48;
    act(() => player.wavesurfers[0].emit("ready"));

    expect(player.seekTo).toHaveBeenCalledTimes(1);
    expect(player.seekTo).toHaveBeenCalledWith(ROW_TIME / 48);
  });

  it("does not apply a seek made before the recording mounts to the next call when the first never loads", async () => {
    const user = userEvent.setup();
    const { rerender } = render(drawer(CALL_A, { recording: false }));
    await clickRow(user);

    // The recording mounts on one call and is still painting when the drawer
    // moves on to the next call in place.
    rerender(drawer(CALL_A));
    const callA = latest();
    const callASeek = vi.spyOn(callA, "setTime");
    rerender(drawer(CALL_B));
    const callB = latest();
    expect(callB).not.toBe(callA);
    const callBSeek = vi.spyOn(callB, "setTime");
    act(() => callB.succeed());

    expect(callBSeek).not.toHaveBeenCalled();
    expect(callASeek).not.toHaveBeenCalled();
  });

  it.each([
    [
      "rebuilt",
      ({ rerender }) =>
        rerender(
          drawer({ ...CALL_A, url: "https://example.test/call-a-2.wav" }),
        ),
    ],
    ["unmounted", ({ unmount }) => unmount()],
  ])(
    "stops polling and disconnects the resize observer when the player is %s",
    (_, tearDown) => {
      const cancelFrame = vi.fn();
      const disconnect = vi.fn();
      // Every frame gets id 0, which is a valid id.
      vi.stubGlobal("requestAnimationFrame", () => 0);
      vi.stubGlobal("cancelAnimationFrame", cancelFrame);
      vi.stubGlobal(
        "ResizeObserver",
        class {
          observe() {}

          disconnect() {
            disconnect();
          }
        },
      );
      const view = render(drawer(CALL_A));
      act(() => latest().succeed());
      expect(cancelFrame).not.toHaveBeenCalled();
      expect(disconnect).not.toHaveBeenCalled();

      tearDown(view);
      expect(cancelFrame).toHaveBeenCalledWith(0);
      expect(disconnect).toHaveBeenCalledTimes(1);
    },
  );
});

describe("voiceAudioStore — player handoff", () => {
  // Reads one scope's store the way a component does.
  const openStore = () => {
    const store = {};
    const Reader = () => {
      store.state = useVoiceAudioStore((s) => s);
      return null;
    };
    render(
      <VoiceAudioScope>
        <Reader />
      </VoiceAudioScope>,
    );
    return store;
  };
  const fakePlayer = () => ({ setTime: vi.fn() });

  it("applies a queued seek once, to the player it stores", () => {
    const store = openStore();
    const first = fakePlayer();
    const second = fakePlayer();

    act(() => store.state.seekTo(7));
    act(() => store.state.setInstance({ multitrack: first, wavesurfers: [] }));
    expect(first.setTime).toHaveBeenCalledTimes(1);
    expect(first.setTime).toHaveBeenCalledWith(7);
    expect(store.state.pendingSeek).toBeNull();

    act(() => store.state.clearInstance(first));
    act(() => store.state.setInstance({ multitrack: second, wavesurfers: [] }));
    expect(second.setTime).not.toHaveBeenCalled();
  });

  it("keeps the stored player when an earlier one is released", () => {
    const store = openStore();
    const earlier = fakePlayer();
    const current = fakePlayer();
    act(() => store.state.setInstance({ multitrack: earlier, wavesurfers: [] }));
    act(() => store.state.setInstance({ multitrack: current, wavesurfers: [] }));

    act(() => store.state.clearInstance(earlier));
    expect(store.state.multitrack).toBe(current);

    act(() => store.state.clearInstance(current));
    expect(store.state.multitrack).toBeNull();
  });
});
