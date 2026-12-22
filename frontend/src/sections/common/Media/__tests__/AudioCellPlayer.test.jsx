import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import AudioCellPlayer from "../AudioCellPlayer";
import { placeholderPeaks } from "../audioCellMedia";
import { stopAllAudio } from "../audioBus";

class FakeAudio {
  constructor(initialSrc = "") {
    this._src = "";
    this.srcHistory = [];
    this.preload = "auto";
    this.duration = NaN;
    this.currentTime = 0;
    this.paused = true;
    this.playCalls = 0;
    this.pauseCalls = 0;
    this.listeners = new Map();
    this.playImpl = () => Promise.resolve();
    if (initialSrc) {
      this.src = initialSrc;
    }
    FakeAudio.instances.push(this);
  }

  get src() {
    return this._src;
  }

  set src(value) {
    this._src = value;
    this.srcHistory.push(value);
  }

  removeAttribute(name) {
    if (name === "src") {
      this._src = "";
    }
  }

  addEventListener(type, fn) {
    if (!this.listeners.has(type)) {
      this.listeners.set(type, new Set());
    }
    this.listeners.get(type).add(fn);
  }

  removeEventListener(type, fn) {
    this.listeners.get(type)?.delete(fn);
  }

  emit(type) {
    const handlers = Array.from(this.listeners.get(type) ?? []);
    handlers.forEach((fn) => fn(new Event(type)));
  }

  listenerCount(type) {
    if (type) return this.listeners.get(type)?.size ?? 0;
    let total = 0;
    this.listeners.forEach((set) => {
      total += set.size;
    });
    return total;
  }

  play() {
    this.playCalls += 1;
    this.paused = false;
    return this.playImpl(this);
  }

  pause() {
    this.pauseCalls += 1;
    this.paused = true;
  }
}

FakeAudio.instances = [];

describe("AudioCellPlayer", () => {
  let originalAudio;
  let originalFetch;
  let originalCreateObjectURL;
  let originalRevokeObjectURL;

  beforeEach(() => {
    FakeAudio.instances = [];
    originalAudio = globalThis.Audio;
    originalFetch = globalThis.fetch;
    originalCreateObjectURL = URL.createObjectURL;
    originalRevokeObjectURL = URL.revokeObjectURL;

    globalThis.Audio = FakeAudio;
    globalThis.fetch = vi.fn();
    URL.createObjectURL = vi.fn(() => "blob:http://localhost:3000/audio-1");
    URL.revokeObjectURL = vi.fn();
    stopAllAudio();
  });

  afterEach(() => {
    stopAllAudio();
    globalThis.Audio = originalAudio;
    globalThis.fetch = originalFetch;
    URL.createObjectURL = originalCreateObjectURL;
    URL.revokeObjectURL = originalRevokeObjectURL;
    vi.restoreAllMocks();
  });

  it("preloads metadata for a bare audio URL without duration_ms and updates duration on loadedmetadata", () => {
    render(
      <AudioCellPlayer
        mediaRef={{
          kind: "audio",
          url: "https://cdn.example.com/clip.wav",
          name: "clip.wav",
        }}
      />,
    );

    expect(screen.getByText("—")).toBeInTheDocument();
    expect(FakeAudio.instances).toHaveLength(1);
    const probe = FakeAudio.instances[0];
    expect(probe.preload).toBe("metadata");
    expect(probe.src).toBe("https://cdn.example.com/clip.wav");
    expect(probe.playCalls).toBe(0);

    act(() => {
      probe.duration = 12.4;
      probe.emit("loadedmetadata");
    });

    expect(screen.getByText("0:12")).toBeInTheDocument();
    expect(probe.listenerCount()).toBe(0);
    expect(probe.src).toBe("");
    expect(globalThis.fetch).not.toHaveBeenCalled();
  });

  it("cleans up metadata probe listeners and detaches Audio when unmounted before loadedmetadata", () => {
    const { unmount } = render(
      <AudioCellPlayer
        mediaRef={{
          kind: "audio",
          url: "https://cdn.example.com/slow.wav",
        }}
      />,
    );

    expect(FakeAudio.instances).toHaveLength(1);
    const probe = FakeAudio.instances[0];
    expect(probe.listenerCount()).toBeGreaterThan(0);

    unmount();

    expect(probe.listenerCount()).toBe(0);
    expect(probe.src).toBe("");
  });

  it("handles unplayable https URLs during metadata preload gracefully without calling fetch", () => {
    render(
      <AudioCellPlayer
        mediaRef={{
          kind: "audio",
          url: "https://cdn.example.com/missing.wav",
        }}
      />,
    );

    const probe = FakeAudio.instances[0];
    act(() => {
      probe.emit("error");
    });

    expect(screen.getByText("—")).toBeInTheDocument();
    expect(globalThis.fetch).not.toHaveBeenCalled();
    expect(probe.listenerCount()).toBe(0);
    expect(probe.src).toBe("");
  });

  it("handles non-finite loadedmetadata duration gracefully", () => {
    render(
      <AudioCellPlayer
        mediaRef={{
          kind: "audio",
          url: "https://cdn.example.com/stream.wav",
        }}
      />,
    );

    const probe = FakeAudio.instances[0];
    act(() => {
      probe.duration = Infinity;
      probe.emit("loadedmetadata");
    });

    expect(screen.getByText("—")).toBeInTheDocument();
    expect(probe.listenerCount()).toBe(0);
  });

  it("bounds concurrent metadata probes and cancels queued probes on unmount", async () => {
    const urls = Array.from(
      { length: 6 },
      (_, index) => `https://cdn.example.com/row-${index}.wav`,
    );
    const { unmount } = render(
      <>
        {urls.map((url) => (
          <AudioCellPlayer key={url} mediaRef={{ kind: "audio", url }} />
        ))}
      </>,
    );

    expect(FakeAudio.instances).toHaveLength(4);

    act(() => {
      FakeAudio.instances[0].duration = 5;
      FakeAudio.instances[0].emit("loadedmetadata");
    });

    await waitFor(() => {
      expect(FakeAudio.instances).toHaveLength(5);
    });

    unmount();
    await act(async () => {
      await Promise.resolve();
    });

    // The 6th row was cancelled while queued and never created an Audio element.
    expect(FakeAudio.instances).toHaveLength(5);
    FakeAudio.instances.forEach((instance) => {
      expect(instance.listenerCount()).toBe(0);
      expect(instance.src).toBe("");
    });
  });

  it("renders existing duration_ms immediately without redundant metadata preload", () => {
    render(
      <AudioCellPlayer
        mediaRef={{
          kind: "audio",
          url: "https://cdn.example.com/known.wav",
          duration_ms: 108000,
        }}
      />,
    );

    expect(screen.getByText("1:48")).toBeInTheDocument();
    expect(FakeAudio.instances).toHaveLength(0);
    expect(globalThis.fetch).not.toHaveBeenCalled();
  });

  it("renders zero duration_ms immediately without metadata preload", () => {
    render(
      <AudioCellPlayer
        mediaRef={{
          kind: "audio",
          url: "https://cdn.example.com/empty.wav",
          duration_ms: 0,
        }}
      />,
    );

    expect(screen.getByText("0:00")).toBeInTheDocument();
    expect(FakeAudio.instances).toHaveLength(0);
  });

  it("falls back to fetch -> Blob URL on http:// CSP load error during metadata preload, plays via blob, and revokes on unmount", async () => {
    const audioBlob = new Blob(["wav-bytes"], { type: "audio/wav" });
    globalThis.fetch.mockResolvedValue({
      ok: true,
      blob: () => Promise.resolve(audioBlob),
    });

    const { container, unmount } = render(
      <AudioCellPlayer
        mediaRef={{
          kind: "audio",
          url: "http://localhost:9000/bucket/clip.wav",
          name: "clip.wav",
        }}
      />,
    );

    expect(FakeAudio.instances).toHaveLength(1);
    const probe = FakeAudio.instances[0];
    expect(probe.src).toBe("http://localhost:9000/bucket/clip.wav");

    act(() => {
      probe.emit("error");
    });

    await waitFor(() => {
      expect(probe.src).toBe("blob:http://localhost:3000/audio-1");
    });

    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
    expect(globalThis.fetch).toHaveBeenCalledWith(
      "http://localhost:9000/bucket/clip.wav",
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(URL.createObjectURL).toHaveBeenCalledWith(audioBlob);

    act(() => {
      probe.duration = 7.6;
      probe.emit("loadedmetadata");
    });

    expect(screen.getByText("0:08")).toBeInTheDocument();
    expect(probe.listenerCount()).toBe(0);

    // Click play: reuses the resolved blob URL without re-fetching.
    fireEvent.click(screen.getByRole("button", { name: "Play audio" }));

    await waitFor(() => {
      expect(
        container.querySelector('[data-audio-cell="playing"]'),
      ).toBeInTheDocument();
    });

    expect(FakeAudio.instances).toHaveLength(2);
    const player = FakeAudio.instances[1];
    expect(player.src).toBe("blob:http://localhost:3000/audio-1");
    expect(globalThis.fetch).toHaveBeenCalledTimes(1);

    unmount();

    expect(player.pauseCalls).toBeGreaterThanOrEqual(1);
    expect(player.listenerCount()).toBe(0);
    expect(URL.revokeObjectURL).toHaveBeenCalledTimes(1);
    expect(URL.revokeObjectURL).toHaveBeenCalledWith(
      "blob:http://localhost:3000/audio-1",
    );
  });

  it("falls back to fetch -> Blob URL on http:// play error when duration_ms was already known and revokes on unmount", async () => {
    const audioBlob = new Blob(["wav-bytes"], { type: "audio/wav" });
    globalThis.fetch.mockResolvedValue({
      ok: true,
      blob: () => Promise.resolve(audioBlob),
    });

    const { container, unmount } = render(
      <AudioCellPlayer
        mediaRef={{
          kind: "audio",
          url: "http://minio.local:9000/bucket/voice.wav",
          duration_ms: 42000,
        }}
      />,
    );

    expect(screen.getByText("0:42")).toBeInTheDocument();
    expect(FakeAudio.instances).toHaveLength(0);

    const playButton = screen.getByRole("button", { name: "Play audio" });
    fireEvent.click(playButton);

    expect(FakeAudio.instances).toHaveLength(1);
    const player = FakeAudio.instances[0];
    expect(player.src).toBe("http://minio.local:9000/bucket/voice.wav");

    // Simulate CSP media-src blocking the http:// source on play.
    act(() => {
      player.emit("error");
    });

    await waitFor(() => {
      expect(player.src).toBe("blob:http://localhost:3000/audio-1");
      expect(
        container.querySelector('[data-audio-cell="playing"]'),
      ).toBeInTheDocument();
    });

    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
    expect(player.playCalls).toBe(2);

    unmount();

    expect(URL.revokeObjectURL).toHaveBeenCalledTimes(1);
    expect(URL.revokeObjectURL).toHaveBeenCalledWith(
      "blob:http://localhost:3000/audio-1",
    );
  });

  it("marks playback failed cleanly when both native load and http:// fallback fetch fail", async () => {
    globalThis.fetch.mockResolvedValue({ ok: false, status: 403 });

    const { container } = render(
      <AudioCellPlayer
        mediaRef={{
          kind: "audio",
          url: "http://minio.local:9000/bucket/forbidden.wav",
          duration_ms: 5000,
        }}
      />,
    );

    const playButton = screen.getByRole("button", { name: "Play audio" });
    fireEvent.click(playButton);

    const player = FakeAudio.instances[0];
    act(() => {
      player.emit("error");
    });

    await waitFor(() => {
      expect(playButton).toBeDisabled();
    });

    expect(
      container.querySelector('[data-audio-cell="paused"]'),
    ).toBeInTheDocument();
    expect(URL.createObjectURL).not.toHaveBeenCalled();
  });

  it("aborts in-flight http:// fallback fetch on unmount without creating a leaked object URL", async () => {
    let resolveFetch;
    let capturedSignal;
    globalThis.fetch.mockImplementation((_url, init) => {
      capturedSignal = init?.signal;
      return new Promise((resolve) => {
        resolveFetch = resolve;
      });
    });

    const { unmount } = render(
      <AudioCellPlayer
        mediaRef={{
          kind: "audio",
          url: "http://localhost:9000/bucket/slow-fallback.wav",
        }}
      />,
    );

    const probe = FakeAudio.instances[0];
    act(() => {
      probe.emit("error");
    });

    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
    expect(capturedSignal).toBeDefined();
    expect(capturedSignal.aborted).toBe(false);

    unmount();

    expect(capturedSignal.aborted).toBe(true);

    // Even if fetch settles after unmount, no object URL is created.
    await act(async () => {
      resolveFetch({
        ok: true,
        blob: () => Promise.resolve(new Blob(["late"])),
      });
    });

    expect(URL.createObjectURL).not.toHaveBeenCalled();
  });

  it("deduplicates http:// fallback when play() rejects before the error event fires", async () => {
    const audioBlob = new Blob(["wav-bytes"], { type: "audio/wav" });
    globalThis.fetch.mockResolvedValue({
      ok: true,
      blob: () => Promise.resolve(audioBlob),
    });

    const { container, unmount } = render(
      <AudioCellPlayer
        mediaRef={{
          kind: "audio",
          url: "http://minio.local:9000/bucket/reject-first.wav",
          duration_ms: 15000,
        }}
      />,
    );

    const playButton = screen.getByRole("button", { name: "Play audio" });
    // First play rejects with NotSupportedError (as browsers do on CSP block),
    // second play (on blob: URL) resolves.
    const originalPlay = FakeAudio.prototype.play;
    const playSpy = vi
      .spyOn(FakeAudio.prototype, "play")
      .mockImplementationOnce(function firstPlay() {
        this.playCalls += 1;
        return Promise.reject(
          new DOMException("Blocked by CSP", "NotSupportedError"),
        );
      })
      .mockImplementation(originalPlay);

    fireEvent.click(playButton);
    const player = FakeAudio.instances[0];
    act(() => {
      player.emit("error");
    });

    await waitFor(() => {
      expect(player.src).toBe("blob:http://localhost:3000/audio-1");
      expect(
        container.querySelector('[data-audio-cell="playing"]'),
      ).toBeInTheDocument();
    });

    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
    playSpy.mockRestore();

    unmount();
    expect(URL.revokeObjectURL).toHaveBeenCalledWith(
      "blob:http://localhost:3000/audio-1",
    );
  });

  it("does not trigger fetch fallback when an https:// audio URL fails during play", async () => {
    render(
      <AudioCellPlayer
        mediaRef={{
          kind: "audio",
          url: "https://cdn.example.com/corrupt.wav",
          duration_ms: 9000,
        }}
      />,
    );

    const playButton = screen.getByRole("button", { name: "Play audio" });
    fireEvent.click(playButton);

    const player = FakeAudio.instances[0];
    act(() => {
      player.emit("error");
    });

    await waitFor(() => {
      expect(playButton).toBeDisabled();
    });

    expect(globalThis.fetch).not.toHaveBeenCalled();
    expect(URL.createObjectURL).not.toHaveBeenCalled();
  });

  // The ▶ always shows (every other audio player in the app does); with no
  // peaks, stable stand-in bars replace the flat dashed line.
  it("shows the play button at rest, not only on hover", () => {
    render(
      <AudioCellPlayer
        mediaRef={{
          kind: "audio",
          url: "https://x.test/a.mp3",
          duration_ms: 5000,
        }}
      />,
    );
    const play = screen.getByRole("button", { name: "Play audio" });
    expect(play).toBeVisible();
    expect(window.getComputedStyle(play).opacity).not.toBe("0");
  });

  it("draws stand-in bars, not a flat line, when there are no peaks", () => {
    const { container } = render(
      <AudioCellPlayer
        mediaRef={{
          kind: "audio",
          url: "https://x.test/a.mp3",
          duration_ms: 5000,
        }}
      />,
    );
    expect(
      container.querySelector('[data-audio-wave="placeholder"]'),
    ).not.toBeNull();
    expect(
      container.querySelectorAll("[data-mini-waveform] rect").length,
    ).toBeGreaterThan(10);
    expect(container.querySelector("[data-mini-waveform] line")).toBeNull();
  });

  it("gives each recording the same stand-in shape every time", () => {
    expect(placeholderPeaks("https://x.test/a.mp3")).toEqual(
      placeholderPeaks("https://x.test/a.mp3"),
    );
    expect(placeholderPeaks("https://x.test/a.mp3")).not.toEqual(
      placeholderPeaks("https://x.test/b.mp3"),
    );
  });

  it("draws the waveform when peaks exist", () => {
    const { container } = render(
      <AudioCellPlayer
        mediaRef={{
          kind: "audio",
          url: "https://x.test/a.mp3",
          duration_ms: 5000,
          peaks: [0.2, 0.8, 0.5, 0.3],
        }}
      />,
    );
    expect(container.querySelector("[data-mini-waveform] rect")).not.toBeNull();
    expect(container.querySelector('[data-audio-wave="peaks"]')).not.toBeNull();
  });

  it("renders as a voice-note pill", () => {
    const { container } = render(
      <AudioCellPlayer
        mediaRef={{
          kind: "audio",
          url: "https://x.test/a.mp3",
          duration_ms: 5000,
        }}
      />,
    );
    const pill = container.querySelector("[data-audio-cell]");
    expect(window.getComputedStyle(pill).width).toBe("fit-content");
    expect(window.getComputedStyle(pill).borderRadius).not.toBe("0px");
  });

  // Grids skip their row click (drawer) for anything inside
  // .audio-control-btn, so the whole pill must carry it.
  it("marks the pill so grids don't open the row drawer on click", () => {
    const { container } = render(
      <AudioCellPlayer
        mediaRef={{
          kind: "audio",
          url: "https://x.test/a.mp3",
          duration_ms: 5000,
        }}
      />,
    );
    const wave = container.querySelector("[data-audio-wave]");
    expect(wave.closest(".audio-control-btn")).not.toBeNull();
  });

  it("jumps to the clicked point on the waveform", async () => {
    const { container } = render(
      <AudioCellPlayer
        mediaRef={{
          kind: "audio",
          url: "https://x.test/a.mp3",
          duration_ms: 10000,
        }}
      />,
    );
    const wave = container.querySelector("[data-audio-wave]");
    wave.getBoundingClientRect = () => ({
      left: 100,
      width: 80,
      top: 0,
      height: 20,
    });

    fireEvent.click(screen.getByRole("button", { name: "Play audio" }));
    const audio = FakeAudio.instances.at(-1);
    audio.duration = 10;
    await act(async () => {
      audio.emit("loadedmetadata");
    });

    const onRowClick = vi.fn();
    container.parentElement.addEventListener("click", onRowClick);
    fireEvent.click(wave, { clientX: 140 });
    expect(audio.currentTime).toBe(5);
    expect(onRowClick).not.toHaveBeenCalled();
  });

  it("starts from the clicked point when paused and not loaded yet", async () => {
    const { container } = render(
      <AudioCellPlayer
        mediaRef={{
          kind: "audio",
          url: "https://x.test/a.mp3",
          duration_ms: 10000,
        }}
      />,
    );
    const wave = container.querySelector("[data-audio-wave]");
    wave.getBoundingClientRect = () => ({
      left: 0,
      width: 80,
      top: 0,
      height: 20,
    });
    fireEvent.click(wave, { clientX: 20 });
    const audio = FakeAudio.instances.at(-1);
    audio.duration = 8;
    await act(async () => {
      audio.emit("loadedmetadata");
    });
    expect(audio.currentTime).toBe(2);
    expect(audio.playCalls).toBeGreaterThan(0);
  });
});
