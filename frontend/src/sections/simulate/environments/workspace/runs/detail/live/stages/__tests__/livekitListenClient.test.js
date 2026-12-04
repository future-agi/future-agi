import { afterEach, describe, expect, it, vi } from "vitest";
import { RoomEvent, Track } from "livekit-client";

const mockRooms = vi.hoisted(() => []);

vi.mock("livekit-client", () => {
  const MockRoomEvent = {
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

import { createLivekitListenClient } from "../livekitListenClient";

function createFakeTrack(kind = Track.Kind.Audio) {
  return {
    kind,
    attach: vi.fn((element) => {
      const mediaElement = element ?? document.createElement("audio");
      mediaElement.play = vi.fn(() => Promise.resolve());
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

  it("connects read-only with autoSubscribe, attaches existing and subscribed audio tracks, and ignores video tracks", async () => {
    const existingAudioTrack = createFakeTrack(Track.Kind.Audio);
    const dynamicAudioTrack = createFakeTrack(Track.Kind.Audio);
    const remoteVideoTrack = createFakeTrack(Track.Kind.Video);
    const onConnected = vi.fn();
    const consoleSpies = [
      vi.spyOn(console, "log").mockImplementation(() => {}),
      vi.spyOn(console, "info").mockImplementation(() => {}),
      vi.spyOn(console, "warn").mockImplementation(() => {}),
      vi.spyOn(console, "error").mockImplementation(() => {}),
    ];

    const secretUrl = "wss://livekit.internal.example";
    const secretToken = "eyJhbGciOiJIUzI1NiJ9.secret-livekit-jwt";

    const client = createLivekitListenClient({ onConnected });
    const connectPromise = client.connect(secretUrl, secretToken);

    expect(mockRooms).toHaveLength(1);
    const room = mockRooms[0];
    room.remoteParticipants.set("agent-1", {
      audioTrackPublications: new Map([
        ["pub-existing", { track: existingAudioTrack }],
      ]),
    });

    await connectPromise;

    expect(room.connect).toHaveBeenCalledWith(secretUrl, secretToken, {
      autoSubscribe: true,
    });
    expect(room.startAudio).toHaveBeenCalledTimes(1);
    expect(room.setMicrophoneEnabled).not.toHaveBeenCalled();
    expect(room.enableCameraAndMicrophone).not.toHaveBeenCalled();
    expect(room.localParticipant.setMicrophoneEnabled).not.toHaveBeenCalled();
    expect(room.localParticipant.publishTrack).not.toHaveBeenCalled();
    expect(onConnected).toHaveBeenCalledTimes(1);
    expect(client.getState()).toMatchObject({
      connected: true,
      muted: false,
      volume: 1,
      attachedTrackCount: 1,
    });

    room.emit(RoomEvent.TrackSubscribed, remoteVideoTrack);
    expect(remoteVideoTrack.attach).not.toHaveBeenCalled();
    expect(client.getState().attachedTrackCount).toBe(1);

    room.emit(RoomEvent.TrackSubscribed, dynamicAudioTrack);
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

    // Credentials are never exposed on the handle or logged.
    const serializedHandle = JSON.stringify(client);
    expect(serializedHandle).not.toContain(secretUrl);
    expect(serializedHandle).not.toContain(secretToken);
    consoleSpies.forEach((spy) => expect(spy).not.toHaveBeenCalled());

    // Detaching one track cleans up its element while keeping the other.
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

    // Tracks subscribed while muted inherit muted state immediately.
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
    client.stop();
    resolveConnect();
    const result = await connectPromise;

    expect(result).toBe(false);
    expect(onConnected).not.toHaveBeenCalled();
    expect(onDisconnected).not.toHaveBeenCalled();
    expect(onError).not.toHaveBeenCalled();
    expect(mockRooms[0].disconnect).toHaveBeenCalledWith(true);
  });

  it("invokes onDisconnected on unexpected RoomEvent.Disconnected and onError on connect rejection or missing credentials", async () => {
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

    // Connect rejection calls onError without logging credentials.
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
    expect(await missingCredsClient.connect("", "")).toBe(false);
    expect(missingCredsError).toHaveBeenCalledTimes(1);
  });
});
