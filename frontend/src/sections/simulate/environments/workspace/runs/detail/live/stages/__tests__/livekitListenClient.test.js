import { afterEach, describe, expect, it, vi } from "vitest";
import { RoomEvent, Track } from "livekit-client";

const mockRooms = vi.hoisted(() => []);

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
      this.connect = vi.fn(async () => {});
      this.disconnect = vi.fn(async () => {});
      this.startAudio = vi.fn(async () => {});
      this.setMicrophoneEnabled = vi.fn();
      this.enableCameraAndMicrophone = vi.fn();
      this.localParticipant = {
        setMicrophoneEnabled: vi.fn(),
        publishTrack: vi.fn(),
      };
      mockRooms.push(this);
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

import {
  createLivekitListenClient,
  isValidLivekitUrl,
} from "../livekitListenClient";

function createFakeTrack(kind = Track.Kind.Audio, { playError = null } = {}) {
  return {
    kind,
    attach: vi.fn((element) => {
      const mediaElement = element ?? document.createElement("audio");
      mediaElement.play = vi.fn(() =>
        playError ? Promise.reject(playError) : Promise.resolve(),
      );
      mediaElement.pause = vi.fn();
      return mediaElement;
    }),
    detach: vi.fn(),
    setVolume: vi.fn(),
  };
}

describe("createLivekitListenClient", () => {
  afterEach(() => {
    mockRooms.length = 0;
    document
      .querySelectorAll("[data-livekit-listen-audio]")
      .forEach((element) => element.remove());
    vi.restoreAllMocks();
  });

  it("connects read-only with autoSubscribe, attaches existing and subscribed audio tracks, and unsubscribes non-audio publications", async () => {
    const existingAudioTrack = createFakeTrack(Track.Kind.Audio);
    const dynamicAudioTrack = createFakeTrack(Track.Kind.Audio);
    const existingVideoPub = {
      kind: Track.Kind.Video,
      setSubscribed: vi.fn(),
    };
    const publishedVideoPub = {
      kind: Track.Kind.Video,
      setSubscribed: vi.fn(),
    };
    const subscribedVideoTrack = createFakeTrack(Track.Kind.Video);
    const subscribedVideoPub = {
      kind: Track.Kind.Video,
      track: subscribedVideoTrack,
      setSubscribed: vi.fn(),
    };
    const onConnected = vi.fn();
    const consoleSpies = [
      vi.spyOn(console, "log").mockImplementation(() => {}),
      vi.spyOn(console, "info").mockImplementation(() => {}),
      vi.spyOn(console, "warn").mockImplementation(() => {}),
      vi.spyOn(console, "error").mockImplementation(() => {}),
    ];

    const secretUrl = "wss://livekit.internal.example";
    const secretToken = "eyJhbGciOiJIUzI1NiJ9.secret-livekit-jwt";

    const client = createLivekitListenClient({
      onConnected,
      createRoom: ({ Room }) => {
        const createdRoom = new Room({
          adaptiveStream: false,
          dynacast: false,
          disconnectOnPageLeave: true,
        });
        createdRoom.remoteParticipants.set("agent-1", {
          trackPublications: new Map([
            [
              "pub-existing-audio",
              { kind: Track.Kind.Audio, track: existingAudioTrack },
            ],
            ["pub-existing-video", existingVideoPub],
          ]),
          audioTrackPublications: new Map([
            [
              "pub-existing-audio",
              { kind: Track.Kind.Audio, track: existingAudioTrack },
            ],
          ]),
        });
        return createdRoom;
      },
    });
    expect(await client.connect(secretUrl, secretToken)).toBe(true);
    expect(mockRooms).toHaveLength(1);
    const room = mockRooms[0];

    expect(room.connect).toHaveBeenCalledWith(secretUrl, secretToken, {
      autoSubscribe: true,
    });
    expect(room.startAudio).toHaveBeenCalledTimes(1);
    expect(room.setMicrophoneEnabled).not.toHaveBeenCalled();
    expect(room.enableCameraAndMicrophone).not.toHaveBeenCalled();
    expect(room.localParticipant.setMicrophoneEnabled).not.toHaveBeenCalled();
    expect(room.localParticipant.publishTrack).not.toHaveBeenCalled();
    expect(existingVideoPub.setSubscribed).toHaveBeenCalledWith(false);
    expect(onConnected).toHaveBeenCalledTimes(1);
    expect(client.getState()).toMatchObject({
      connected: true,
      muted: false,
      volume: 1,
      attachedTrackCount: 1,
    });

    room.emit(RoomEvent.TrackPublished, publishedVideoPub);
    expect(publishedVideoPub.setSubscribed).toHaveBeenCalledWith(false);

    room.emit(
      RoomEvent.TrackSubscribed,
      subscribedVideoTrack,
      subscribedVideoPub,
    );
    expect(subscribedVideoTrack.attach).not.toHaveBeenCalled();
    expect(subscribedVideoPub.setSubscribed).toHaveBeenCalledWith(false);
    expect(client.getState().attachedTrackCount).toBe(1);

    room.emit(RoomEvent.TrackSubscribed, dynamicAudioTrack, {
      kind: Track.Kind.Audio,
      setSubscribed: vi.fn(),
    });
    expect(dynamicAudioTrack.attach).toHaveBeenCalledTimes(1);
    expect(client.getState().attachedTrackCount).toBe(2);

    // Duplicate subscription for the same track does not double-attach.
    room.emit(RoomEvent.TrackSubscribed, dynamicAudioTrack);
    expect(dynamicAudioTrack.attach).toHaveBeenCalledTimes(1);

    const attachedNodes = document.querySelectorAll(
      "[data-livekit-listen-audio]",
    );
    expect(attachedNodes).toHaveLength(2);
    attachedNodes.forEach((node) => {
      expect(node.tagName).toBe("AUDIO");
      expect(node.style.display).toBe("none");
      expect(node.outerHTML).not.toContain(secretUrl);
      expect(node.outerHTML).not.toContain(secretToken);
    });

    const serializedHandle = JSON.stringify(client);
    expect(serializedHandle).not.toContain(secretUrl);
    expect(serializedHandle).not.toContain(secretToken);
    consoleSpies.forEach((spy) => expect(spy).not.toHaveBeenCalled());

    room.emit(RoomEvent.TrackUnsubscribed, dynamicAudioTrack);
    expect(dynamicAudioTrack.detach).toHaveBeenCalledTimes(1);
    expect(client.getState().attachedTrackCount).toBe(1);
    expect(
      document.querySelectorAll("[data-livekit-listen-audio]"),
    ).toHaveLength(1);

    client.stop();
    expect(existingAudioTrack.detach).toHaveBeenCalledTimes(1);
    expect(room.disconnect).toHaveBeenCalledWith(true);
    expect(
      document.querySelectorAll("[data-livekit-listen-audio]"),
    ).toHaveLength(0);
  });

  it("rejects non-ws/wss, credentialed, and malformed LiveKit URLs before creating a Room", async () => {
    const invalidUrls = [
      "https://livekit.example",
      "http://localhost:7880",
      "ftp://livekit.example",
      "wss:livekit.example",
      "wss://livekit.example/#fragment",
      "not-a-valid-url",
      "wss://user:pass@livekit.example",
      "ws://user@livekit.example",
      "",
    ];

    for (const badUrl of invalidUrls) {
      expect(isValidLivekitUrl(badUrl)).toBe(false);
      const createRoom = vi.fn();
      const onError = vi.fn();
      const onConnected = vi.fn();
      const client = createLivekitListenClient({
        createRoom,
        onError,
        onConnected,
      });
      const ok = await client.connect(badUrl, "secret-jwt-token");
      expect(ok).toBe(false);
      expect(createRoom).not.toHaveBeenCalled();
      expect(onConnected).not.toHaveBeenCalled();
      expect(onError).toHaveBeenCalledTimes(1);
      expect(onError).toHaveBeenCalledWith();
    }

    expect(isValidLivekitUrl("ws://localhost:7880")).toBe(true);
    expect(isValidLivekitUrl("wss://livekit.example")).toBe(true);
  });

  it("disconnects and surfaces onError when room.startAudio() or audio element play() is blocked", async () => {
    // 1. room.startAudio() rejects -> disconnects cleanly, invokes onError, never invokes onConnected.
    const startAudioError = vi.fn();
    const startAudioConnected = vi.fn();
    const startAudioRoom = {
      on: vi.fn(),
      off: vi.fn(),
      remoteParticipants: new Map(),
      connect: vi.fn(async () => {}),
      startAudio: vi.fn(async () => {
        throw new Error("NotAllowedError");
      }),
      disconnect: vi.fn(async () => {}),
    };
    const startAudioClient = createLivekitListenClient({
      onConnected: startAudioConnected,
      onError: startAudioError,
      createRoom: () => startAudioRoom,
    });
    expect(
      await startAudioClient.connect("wss://lk.example", "token-autoplay"),
    ).toBe(false);
    expect(startAudioConnected).not.toHaveBeenCalled();
    expect(startAudioError).toHaveBeenCalledTimes(1);
    expect(startAudioRoom.disconnect).toHaveBeenCalledWith(true);

    // 2. Existing remote audio track element.play() rejects during connect -> disconnects cleanly and surfaces onError.
    const existingPlayError = vi.fn();
    const existingPlayConnected = vi.fn();
    const blockedExistingTrack = createFakeTrack(Track.Kind.Audio, {
      playError: new Error("NotAllowedError"),
    });
    const existingPlayClient = createLivekitListenClient({
      onConnected: existingPlayConnected,
      onError: existingPlayError,
      createRoom: ({ Room }) => {
        const createdRoom = new Room();
        createdRoom.remoteParticipants.set("agent-1", {
          audioTrackPublications: new Map([
            [
              "pub-blocked",
              { kind: Track.Kind.Audio, track: blockedExistingTrack },
            ],
          ]),
        });
        return createdRoom;
      },
    });
    expect(
      await existingPlayClient.connect(
        "wss://lk.example",
        "token-existing-play",
      ),
    ).toBe(false);
    const existingRoom = mockRooms[0];
    expect(existingPlayConnected).not.toHaveBeenCalled();
    expect(existingPlayError).toHaveBeenCalledTimes(1);
    expect(blockedExistingTrack.detach).toHaveBeenCalledTimes(1);
    expect(existingRoom.disconnect).toHaveBeenCalledWith(true);
    expect(
      document.querySelectorAll("[data-livekit-listen-audio]"),
    ).toHaveLength(0);

    // 3. Dynamically subscribed audio track element.play() rejects after connect -> disconnects cleanly and surfaces onError.
    const dynamicPlayError = vi.fn();
    const dynamicPlayClient = createLivekitListenClient({
      onError: dynamicPlayError,
    });
    expect(
      await dynamicPlayClient.connect("wss://lk.example", "token-dynamic-play"),
    ).toBe(true);
    const dynamicRoom = mockRooms[1];
    const blockedDynamicTrack = createFakeTrack(Track.Kind.Audio, {
      playError: new Error("NotAllowedError"),
    });
    dynamicRoom.emit(RoomEvent.TrackSubscribed, blockedDynamicTrack, {
      kind: Track.Kind.Audio,
    });
    await Promise.resolve();
    await Promise.resolve();
    expect(dynamicPlayError).toHaveBeenCalledTimes(1);
    expect(blockedDynamicTrack.detach).toHaveBeenCalledTimes(1);
    expect(dynamicRoom.disconnect).toHaveBeenCalledWith(true);
    expect(dynamicPlayClient.getState().connected).toBe(false);
    expect(
      document.querySelectorAll("[data-livekit-listen-audio]"),
    ).toHaveLength(0);
  });

  it("awaits TrackSubscribed play() promises fired during startAudio before reporting connected, and fails without onConnected if rejected", async () => {
    let resolveStartAudio;
    let rejectDeferredPlay;
    const onConnected = vi.fn();
    const onError = vi.fn();

    const subscribedTrack = {
      kind: Track.Kind.Audio,
      attach: vi.fn((element) => {
        const audioElement = element ?? document.createElement("audio");
        audioElement.play = vi.fn(
          () =>
            new Promise((_resolve, reject) => {
              rejectDeferredPlay = reject;
            }),
        );
        audioElement.pause = vi.fn();
        return audioElement;
      }),
      detach: vi.fn(),
      setVolume: vi.fn(),
    };

    const client = createLivekitListenClient({
      onConnected,
      onError,
      createRoom: () => {
        const listeners = new Map();
        const room = {
          remoteParticipants: new Map(),
          on(eventName, handler) {
            if (!listeners.has(eventName)) listeners.set(eventName, new Set());
            listeners.get(eventName).add(handler);
          },
          off(eventName, handler) {
            listeners.get(eventName)?.delete(handler);
          },
          emit(eventName, ...args) {
            for (const handler of Array.from(listeners.get(eventName) ?? [])) {
              handler(...args);
            }
          },
          connect: vi.fn(async () => {}),
          startAudio: vi.fn(
            () =>
              new Promise((resolve) => {
                resolveStartAudio = resolve;
              }),
          ),
          disconnect: vi.fn(async () => {}),
        };
        mockRooms.push(room);
        return room;
      },
    });

    const connectPromise = client.connect("wss://lk.example", "token-race");
    await Promise.resolve();
    await Promise.resolve();

    const room = mockRooms[0];
    // Track arrives while startAudio() is still pending.
    room.emit(RoomEvent.TrackSubscribed, subscribedTrack, {
      kind: Track.Kind.Audio,
    });
    resolveStartAudio();
    await Promise.resolve();

    // connect() must still wait for the in-flight play() before reporting connected.
    expect(onConnected).not.toHaveBeenCalled();

    rejectDeferredPlay(new Error("NotAllowedError"));
    expect(await connectPromise).toBe(false);
    expect(onConnected).not.toHaveBeenCalled();
    expect(onError).toHaveBeenCalledTimes(1);
    expect(room.disconnect).toHaveBeenCalledWith(true);
    expect(subscribedTrack.detach).toHaveBeenCalledTimes(1);
    expect(
      document.querySelectorAll("[data-livekit-listen-audio]"),
    ).toHaveLength(0);
  });

  it("ignores play() AbortError when an existing track is unsubscribed during initial connect", async () => {
    let rejectExistingPlay;
    const onConnected = vi.fn();
    const onError = vi.fn();

    const existingTrack = {
      kind: Track.Kind.Audio,
      attach: vi.fn((element) => {
        const audioElement = element ?? document.createElement("audio");
        audioElement.play = vi.fn(
          () =>
            new Promise((_resolve, reject) => {
              rejectExistingPlay = reject;
            }),
        );
        audioElement.pause = vi.fn(() => {
          rejectExistingPlay?.(new Error("AbortError"));
        });
        return audioElement;
      }),
      detach: vi.fn(),
      setVolume: vi.fn(),
    };

    const client = createLivekitListenClient({
      onConnected,
      onError,
      createRoom: ({ Room }) => {
        const createdRoom = new Room();
        createdRoom.remoteParticipants.set("agent-1", {
          audioTrackPublications: new Map([
            ["pub-unsub", { kind: Track.Kind.Audio, track: existingTrack }],
          ]),
        });
        return createdRoom;
      },
    });
    const connectPromise = client.connect("wss://lk.example", "token-unsub");
    await vi.waitFor(() => {
      expect(existingTrack.attach).toHaveBeenCalledTimes(1);
    });
    const room = mockRooms[0];
    // Track is unsubscribed while its initial play() is still pending; pause() rejects play() with AbortError.
    room.emit(RoomEvent.TrackUnsubscribed, existingTrack);

    expect(await connectPromise).toBe(true);
    expect(onError).not.toHaveBeenCalled();
    expect(onConnected).toHaveBeenCalledTimes(1);
    expect(client.getState()).toMatchObject({
      connected: true,
      disposed: false,
      attachedTrackCount: 0,
    });
    expect(room.disconnect).not.toHaveBeenCalled();

    client.stop();
  });

  it("applies mute and clamped volume to both attached and newly subscribed audio tracks", async () => {
    const firstTrack = createFakeTrack(Track.Kind.Audio);
    const secondTrack = createFakeTrack(Track.Kind.Audio);
    const client = createLivekitListenClient({ initialVolume: 0.6 });

    await client.connect("wss://lk.example", "token-vol");
    const room = mockRooms[0];

    room.emit(RoomEvent.TrackSubscribed, firstTrack);
    const firstElement = firstTrack.attach.mock.results[0].value;
    expect(firstElement.muted).toBe(false);
    expect(firstElement.volume).toBe(0.6);
    expect(firstTrack.setVolume).toHaveBeenLastCalledWith(0.6);

    client.setMuted(true);
    expect(firstElement.muted).toBe(true);
    expect(firstElement.volume).toBe(0);
    expect(firstTrack.setVolume).toHaveBeenLastCalledWith(0);

    room.emit(RoomEvent.TrackSubscribed, secondTrack);
    const secondElement = secondTrack.attach.mock.results[0].value;
    expect(secondElement.muted).toBe(true);
    expect(secondElement.volume).toBe(0);

    client.setVolume(1.5);
    expect(client.getState().volume).toBe(1);
    expect(firstElement.volume).toBe(0);

    client.setMuted(false);
    expect(firstElement.muted).toBe(false);
    expect(firstElement.volume).toBe(1);
    expect(secondElement.muted).toBe(false);
    expect(secondElement.volume).toBe(1);

    client.setVolume(-0.4);
    expect(client.getState().volume).toBe(0);
    expect(firstElement.volume).toBe(0);

    client.stop();
  });

  it("disconnects safely without firing onConnected if stop() is called during connect()", async () => {
    let resolveConnect;
    const onConnected = vi.fn();
    const onDisconnected = vi.fn();
    const onError = vi.fn();

    const client = createLivekitListenClient({
      onConnected,
      onDisconnected,
      onError,
      createRoom: () => {
        const room = {
          listeners: new Map(),
          remoteParticipants: new Map(),
          on(eventName, handler) {
            this.listeners.set(eventName, handler);
          },
          off: vi.fn(),
          connect: vi.fn(
            () =>
              new Promise((resolve) => {
                resolveConnect = resolve;
              }),
          ),
          startAudio: vi.fn(async () => {}),
          disconnect: vi.fn(async () => {}),
        };
        mockRooms.push(room);
        return room;
      },
    });

    const connectPromise = client.connect("wss://lk.example", "token-abort");
    await vi.waitFor(() => {
      expect(typeof resolveConnect).toBe("function");
    });
    client.stop();
    resolveConnect();
    const result = await connectPromise;

    expect(result).toBe(false);
    expect(onConnected).not.toHaveBeenCalled();
    expect(onDisconnected).not.toHaveBeenCalled();
    expect(onError).not.toHaveBeenCalled();
    expect(mockRooms[0].disconnect).toHaveBeenCalledWith(true);
  });

  it("invokes onDisconnected on unexpected RoomEvent.Disconnected and onError on connect rejection or missing token", async () => {
    const onDisconnected = vi.fn();
    const audioTrack = createFakeTrack(Track.Kind.Audio);

    const client = createLivekitListenClient({ onDisconnected });
    await client.connect("wss://lk.example", "token-drop");
    const room = mockRooms[0];
    room.emit(RoomEvent.TrackSubscribed, audioTrack);

    room.emit(RoomEvent.Disconnected);
    expect(onDisconnected).toHaveBeenCalledTimes(1);
    expect(audioTrack.detach).toHaveBeenCalledTimes(1);
    expect(
      document.querySelectorAll("[data-livekit-listen-audio]"),
    ).toHaveLength(0);

    const rejectError = vi.fn();
    const rejectingClient = createLivekitListenClient({
      onError: rejectError,
      createRoom: () => ({
        on: vi.fn(),
        off: vi.fn(),
        connect: vi.fn(async () => {
          throw new Error("connection refused");
        }),
        disconnect: vi.fn(async () => {}),
      }),
    });
    const ok = await rejectingClient.connect("wss://lk.example", "token-err");
    expect(ok).toBe(false);
    expect(rejectError).toHaveBeenCalledTimes(1);

    const missingCredsError = vi.fn();
    const missingCredsClient = createLivekitListenClient({
      onError: missingCredsError,
    });
    expect(await missingCredsClient.connect("wss://lk.example", "")).toBe(
      false,
    );
    expect(missingCredsError).toHaveBeenCalledTimes(1);
  });

  it("loads livekit-client dynamically only on valid connect(), handles stop() mid-import, and surfaces import failure", async () => {
    const loadLivekitClient = vi.fn(async () => ({
      Room: vi.fn(),
      RoomEvent,
      Track,
    }));

    // Creating a client or rejecting an invalid URL must never trigger dynamic import.
    const invalidClient = createLivekitListenClient({
      loadLivekitClient,
      onError: vi.fn(),
    });
    expect(loadLivekitClient).not.toHaveBeenCalled();
    expect(await invalidClient.connect("https://bad.example", "tok")).toBe(
      false,
    );
    expect(loadLivekitClient).not.toHaveBeenCalled();

    // Stopping while dynamic import is in flight aborts cleanly without constructing a Room.
    let resolveImport;
    const deferredLoad = vi.fn(
      () =>
        new Promise((resolve) => {
          resolveImport = resolve;
        }),
    );
    const createRoom = vi.fn();
    const onConnected = vi.fn();
    const onError = vi.fn();
    const abortingClient = createLivekitListenClient({
      loadLivekitClient: deferredLoad,
      createRoom,
      onConnected,
      onError,
    });
    const abortedConnect = abortingClient.connect("wss://lk.example", "tok-1");
    expect(deferredLoad).toHaveBeenCalledTimes(1);
    abortingClient.stop();
    resolveImport({ Room: vi.fn(), RoomEvent, Track });
    expect(await abortedConnect).toBe(false);
    expect(createRoom).not.toHaveBeenCalled();
    expect(onConnected).not.toHaveBeenCalled();
    expect(onError).not.toHaveBeenCalled();

    // Dynamic import rejection surfaces onError cleanly.
    const onImportError = vi.fn();
    const failingClient = createLivekitListenClient({
      loadLivekitClient: vi.fn(async () => {
        throw new Error("ChunkLoadError");
      }),
      onError: onImportError,
    });
    expect(await failingClient.connect("wss://lk.example", "tok-2")).toBe(
      false,
    );
    expect(onImportError).toHaveBeenCalledTimes(1);
  });
});
