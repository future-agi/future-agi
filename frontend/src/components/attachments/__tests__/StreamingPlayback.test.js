import { describe, expect, it, vi } from "vitest";
import StreamingPlayback from "../StreamingPlayback";

// A stand-in media element: ready to play, never seeking, every media call
// a spy.
function media() {
  const element = new EventTarget();
  Object.assign(element, {
    currentTime: 0,
    readyState: 4,
    seeking: false,
    play: vi.fn().mockResolvedValue(),
    pause: vi.fn(),
    load: vi.fn(),
    removeAttribute: vi.fn(),
  });
  return element;
}

describe("shared streaming transport", () => {
  it.each([1, 2])(
    "synchronizes time, transcript seek and play/pause with %i tracks",
    async (count) => {
      const elements = Array.from({ length: count }, media);
      const player = new StreamingPlayback(elements, 7200);
      const tick = vi.fn();
      player.on("timeupdate", tick);
      await player.play();
      expect(player.isPlaying()).toBe(true);
      // A transcript seek moves every track together.
      player.setTime(7198);
      expect(elements.map((element) => element.currentTime)).toEqual(
        Array(count).fill(7198),
      );
      await vi.waitFor(() => expect(player.isPlaying()).toBe(true));
      elements.forEach((element) => {
        element.currentTime = 7199;
      });
      elements[0].dispatchEvent(new Event("timeupdate"));
      expect(player.getCurrentTime()).toBe(7199);
      expect(tick).toHaveBeenLastCalledWith(7199);
      player.pause();
      expect(player.isPlaying()).toBe(false);
      player.destroy();
      elements.forEach((element) =>
        expect(element.removeAttribute).toHaveBeenCalledWith("src"),
      );
    },
  );

  it("preserves seek and playing intent across grant renewal", async () => {
    const element = media();
    const player = new StreamingPlayback([element], 7200);
    await player.play();
    player.setTime(7000);
    await vi.waitFor(() => expect(player.isPlaying()).toBe(true));
    const startsBeforeRenewal = element.play.mock.calls.length;
    player.replaceSources(["/new-grant"]);
    // The renewed source loads from 0; its metadata puts it back on the clock.
    element.currentTime = 0;
    element.dispatchEvent(new Event("loadedmetadata"));
    expect(element.currentTime).toBe(7000);
    expect(element.preload).toBe("auto");
    await vi.waitFor(() => expect(player.isPlaying()).toBe(true));
    expect(element.play).toHaveBeenCalledTimes(startsBeforeRenewal + 1);
    player.destroy();
  });

  it("stops all tracks when any track fails instead of playing a partial direction", async () => {
    const elements = [media(), media()];
    elements[1].play.mockRejectedValue(new Error("canary-secret"));
    const player = new StreamingPlayback(elements, 100);
    const error = vi.fn();
    player.on("error", error);
    await player.play();
    expect(player.isPlaying()).toBe(false);
    expect(elements[0].pause).toHaveBeenCalled();
    // The rejection's detail never reaches listeners.
    expect(error).toHaveBeenCalledWith(undefined);
    player.destroy();
  });

  it("never resumes or publishes state after cancellation", async () => {
    const element = media();
    let finish;
    element.play.mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const player = new StreamingPlayback([element], 100);
    const playEvent = vi.fn();
    player.on("play", playEvent);
    const pending = player.play();
    player.destroy();
    finish();
    await pending;
    expect(playEvent).not.toHaveBeenCalled();
    expect(player.isPlaying()).toBe(false);
  });

  it("clamps seek and removes listeners on teardown", () => {
    const element = media();
    const player = new StreamingPlayback([element], 100);
    player.setTime(Infinity);
    expect(player.getCurrentTime()).toBe(0);
    player.setTime(-1);
    expect(player.getCurrentTime()).toBe(0);
    player.seekTo(2);
    expect(player.getCurrentTime()).toBe(100);
    player.destroy();
    // A detached element no longer moves the clock.
    element.currentTime = 2;
    element.dispatchEvent(new Event("timeupdate"));
    expect(player.getCurrentTime()).toBe(100);
  });
});

it("does not turn a natural media ending into a synthetic pause on the last timeupdate", async () => {
  const element = media();
  element.duration = 0.2065;
  const player = new StreamingPlayback([element], 0.2);
  const ended = vi.fn();
  player.on("ended", ended);
  await player.play();
  element.currentTime = element.duration;
  const pauses = element.pause.mock.calls.length;
  element.dispatchEvent(new Event("timeupdate"));
  // The last timeupdate before EOF neither pauses nor ends the window...
  expect(element.pause).toHaveBeenCalledTimes(pauses);
  expect(ended).not.toHaveBeenCalled();
  // ...the native ended event does.
  element.dispatchEvent(new Event("ended"));
  expect(ended).toHaveBeenCalledTimes(1);
  expect(player.getCurrentTime()).toBe(0.2);
  player.destroy();
});

it("still stops at a manifest boundary inside a longer native source", async () => {
  const element = media();
  element.duration = 10;
  const player = new StreamingPlayback([element], 1);
  const ended = vi.fn();
  player.on("ended", ended);
  await player.play();
  element.currentTime = 1;
  element.dispatchEvent(new Event("timeupdate"));
  expect(ended).toHaveBeenCalledTimes(1);
  expect(player.isPlaying()).toBe(false);
  player.destroy();
});

it("lets an authorized whole Opus file finish its short container tail, not a segment window", async () => {
  for (const wholeFile of [false, true]) {
    const element = media();
    element.duration = 0.2065;
    const transport = new StreamingPlayback([element], 0.2, { wholeFile });
    const ended = vi.fn();
    transport.on("ended", ended);
    await transport.play();
    // Past the 0.2 s window but short of the 0.2065 s container end.
    element.currentTime = 0.206097;
    element.dispatchEvent(new Event("timeupdate"));
    expect(ended).toHaveBeenCalledTimes(wholeFile ? 0 : 1);
    if (wholeFile) {
      element.currentTime = 0.2065;
      element.dispatchEvent(new Event("ended"));
      expect(ended).toHaveBeenCalledTimes(1);
      expect(transport.getCurrentTime()).toBe(0.2);
    }
    transport.destroy();
  }
});
