import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, userEvent, waitFor } from "src/utils/test-utils";
import CustomWaveRecorder from "../CustomWaveRecorder";
import CustomWaveRecorderContext from "../CustomWaveRecorderContext";

const audio = vi.hoisted(() => ({
  blob: new Blob(["audio"], { type: "audio/webm" }),
  enqueueSnackbar: vi.fn(),
  players: [],
  recorders: [],
  startGate: undefined,
}));

// Like WaveSurfer, destroy() tears down its plugins once and then forgets them.
vi.mock("wavesurfer.js", () => ({
  default: {
    create: () => {
      let plugins = [];
      const player = {
        registerPlugin: (plugin) => {
          plugins.push(plugin);
          return plugin;
        },
        destroy: vi.fn(() => {
          const attached = plugins;
          plugins = [];
          attached.forEach((plugin) => plugin.destroy());
        }),
      };
      audio.players.push(player);
      return player;
    },
  },
}));

vi.mock("wavesurfer.js/dist/plugins/record.esm.js", () => ({
  default: {
    create: () => {
      const handlers = {};
      const recorder = {
        live: false,
        on: (event, handler) => {
          handlers[event] = handler;
        },
        startRecording: vi.fn(async () => {
          await audio.startGate;
          recorder.live = true;
        }),
        stopRecording: vi.fn(() => {
          if (!recorder.live) return;
          recorder.live = false;
          handlers["record-end"]?.(audio.blob);
        }),
        destroy: vi.fn(() => recorder.stopRecording()),
      };
      audio.recorders.push(recorder);
      return recorder;
    },
  },
}));

vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: audio.enqueueSnackbar }),
}));

vi.mock("src/utils/logger", () => ({ default: { error: vi.fn() } }));

const mediaDevicesDescriptor = Object.getOwnPropertyDescriptor(
  navigator,
  "mediaDevices",
);
const getUserMedia = vi.fn();
const stopTrack = vi.fn();
const stream = { getTracks: () => [{ stop: stopTrack }] };

const deferred = () => {
  let resolve;
  let reject;
  const promise = new Promise((onResolve, onReject) => {
    resolve = onResolve;
    reject = onReject;
  });
  return { promise, resolve, reject };
};

const settle = () =>
  act(
    () =>
      new Promise((resolve) => {
        setTimeout(resolve, 0);
      }),
  );

const renderRecorder = ({ isRecording = true } = {}) => {
  const setIsRecording = vi.fn();
  const setRecordedAudio = vi.fn();
  const { unmount } = render(
    <CustomWaveRecorderContext.Provider
      value={{
        isRecording,
        setIsRecording,
        recordedAudio: null,
        setRecordedAudio,
      }}
    >
      <CustomWaveRecorder onClose={vi.fn()} />
    </CustomWaveRecorderContext.Provider>,
  );
  return {
    player: audio.players[0],
    recorder: audio.recorders[0],
    setIsRecording,
    setRecordedAudio,
    unmount,
  };
};

beforeEach(() => {
  audio.players.length = 0;
  audio.recorders.length = 0;
  audio.startGate = undefined;
  audio.enqueueSnackbar.mockClear();
  stopTrack.mockClear();
  getUserMedia.mockReset();
  getUserMedia.mockResolvedValue(stream);
  Object.defineProperty(navigator, "mediaDevices", {
    configurable: true,
    value: { getUserMedia },
  });
});

afterEach(() => {
  if (mediaDevicesDescriptor) {
    Object.defineProperty(navigator, "mediaDevices", mediaDevicesDescriptor);
  } else {
    delete navigator.mediaDevices;
  }
});

describe("closing the recorder", () => {
  it("destroys an active recording once and drops its audio", async () => {
    const { player, recorder, setRecordedAudio, unmount } = renderRecorder();
    await waitFor(() => expect(recorder.live).toBe(true));

    unmount();

    expect(player.destroy).toHaveBeenCalledTimes(1);
    expect(recorder.live).toBe(false);
    expect(setRecordedAudio).not.toHaveBeenCalled();
  });

  it("does not start once a pending permission is granted", async () => {
    const permission = deferred();
    getUserMedia.mockReturnValue(permission.promise);
    const { recorder, unmount } = renderRecorder();
    await waitFor(() => expect(getUserMedia).toHaveBeenCalledTimes(1));

    unmount();
    permission.resolve(stream);
    await settle();

    expect(stopTrack).toHaveBeenCalledTimes(1);
    expect(recorder.startRecording).not.toHaveBeenCalled();
  });

  it("does not ask for access once a pending permission is refused", async () => {
    const permission = deferred();
    getUserMedia.mockReturnValue(permission.promise);
    const { recorder, unmount } = renderRecorder();
    await waitFor(() => expect(getUserMedia).toHaveBeenCalledTimes(1));

    unmount();
    permission.reject(new Error("Permission denied"));
    await settle();

    expect(recorder.startRecording).not.toHaveBeenCalled();
    expect(audio.enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("releases the microphone when a pending automatic start resolves", async () => {
    const start = deferred();
    audio.startGate = start.promise;
    const { recorder, setRecordedAudio, unmount } = renderRecorder();
    await waitFor(() =>
      expect(recorder.startRecording).toHaveBeenCalledTimes(1),
    );

    unmount();
    start.resolve();
    await settle();

    expect(recorder.live).toBe(false);
    expect(setRecordedAudio).not.toHaveBeenCalled();
  });

  it("releases the microphone when a pending manual start resolves", async () => {
    const start = deferred();
    audio.startGate = start.promise;
    const user = userEvent.setup();
    const { recorder, setIsRecording, unmount } = renderRecorder({
      isRecording: false,
    });
    await user.click(screen.getByRole("button"));
    await waitFor(() =>
      expect(recorder.startRecording).toHaveBeenCalledTimes(1),
    );

    unmount();
    start.resolve();
    await settle();

    expect(recorder.live).toBe(false);
    expect(setIsRecording).not.toHaveBeenCalled();
  });
});

describe("stopping the recorder while it is open", () => {
  it("hands over the recorded audio", async () => {
    const user = userEvent.setup();
    const { player, recorder, setIsRecording, setRecordedAudio } =
      renderRecorder();
    await waitFor(() => expect(recorder.live).toBe(true));

    await user.click(screen.getByRole("button"));

    expect(setIsRecording).toHaveBeenCalledWith(false);
    expect(setRecordedAudio).toHaveBeenCalledTimes(1);
    expect(setRecordedAudio).toHaveBeenCalledWith(audio.blob);
    expect(player.destroy).not.toHaveBeenCalled();
  });
});
