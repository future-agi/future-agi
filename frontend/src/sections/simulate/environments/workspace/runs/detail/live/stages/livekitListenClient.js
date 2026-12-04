import { Room, RoomEvent, Track } from "livekit-client";

const DEFAULT_VOLUME = 1;

function clampVolume(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return DEFAULT_VOLUME;
  }
  return Math.min(1, Math.max(0, value));
}

function isAudioTrack(track) {
  return Boolean(track && track.kind === Track.Kind.Audio);
}

/**
 * Read-only LiveKit room audio subscriber for Listen Live.
 * Never requests microphone access, never publishes local tracks,
 * and never logs or retains the LiveKit URL or JWT token on the handle.
 */
export function createLivekitListenClient({
  onConnected,
  onDisconnected,
  onError,
  initialMuted = false,
  initialVolume = DEFAULT_VOLUME,
  createRoom = () =>
    new Room({
      adaptiveStream: false,
      dynacast: false,
      disconnectOnPageLeave: true,
    }),
  container = null,
} = {}) {
  let room = null;
  let disposed = false;
  let intentionalStop = false;
  let connected = false;
  let muted = Boolean(initialMuted);
  let volume = clampVolume(initialVolume);
  const attachedElementsByTrack = new Map();

  function applyAudioSettings(track, element) {
    const effectiveVolume = muted ? 0 : volume;
    if (element) {
      element.muted = muted;
      element.volume = effectiveVolume;
    }
    if (typeof track?.setVolume === "function") {
      try {
        track.setVolume(effectiveVolume);
      } catch {
        // Ignore track volume errors during teardown.
      }
    }
  }

  function attachAudioTrack(track) {
    if (
      disposed ||
      !isAudioTrack(track) ||
      attachedElementsByTrack.has(track)
    ) {
      return;
    }

    let element = null;
    if (
      typeof document !== "undefined" &&
      typeof document.createElement === "function"
    ) {
      const audioElement = document.createElement("audio");
      audioElement.autoplay = true;
      audioElement.playsInline = true;
      audioElement.style.display = "none";
      audioElement.setAttribute("data-livekit-listen-audio", "true");
      element =
        typeof track.attach === "function"
          ? track.attach(audioElement) ?? audioElement
          : audioElement;
    } else if (typeof track.attach === "function") {
      element = track.attach();
    }

    if (!element) return;

    applyAudioSettings(track, element);

    const mountTarget =
      container ?? (typeof document !== "undefined" ? document.body : null);
    if (
      mountTarget &&
      !element.parentNode &&
      typeof mountTarget.appendChild === "function"
    ) {
      mountTarget.appendChild(element);
    }

    if (typeof element.play === "function") {
      Promise.resolve(element.play()).catch(() => {
        // Autoplay restrictions are handled via room.startAudio().
      });
    }

    attachedElementsByTrack.set(track, element);
  }

  function detachAudioTrack(track) {
    const element = attachedElementsByTrack.get(track);
    attachedElementsByTrack.delete(track);
    if (typeof track?.detach === "function") {
      try {
        if (element) {
          track.detach(element);
        } else {
          track.detach();
        }
      } catch {
        // Ignore detach errors on ended tracks.
      }
    }
    if (element) {
      try {
        if (typeof element.pause === "function") {
          element.pause();
        }
        if ("srcObject" in element) {
          element.srcObject = null;
        }
        element.remove?.();
      } catch {
        // Ignore DOM cleanup errors.
      }
    }
  }

  function detachAllTracks() {
    for (const track of Array.from(attachedElementsByTrack.keys())) {
      detachAudioTrack(track);
    }
  }

  function handleTrackSubscribed(track) {
    attachAudioTrack(track);
  }

  function handleTrackUnsubscribed(track) {
    detachAudioTrack(track);
  }

  function handleDisconnected() {
    const activeRoom = room;
    room = null;
    connected = false;
    detachRoomListeners(activeRoom);
    detachAllTracks();
    if (intentionalStop || disposed) {
      return;
    }
    disposed = true;
    onDisconnected?.();
  }

  function detachRoomListeners(targetRoom) {
    if (!targetRoom || typeof targetRoom.off !== "function") return;
    targetRoom.off(RoomEvent.TrackSubscribed, handleTrackSubscribed);
    targetRoom.off(RoomEvent.TrackUnsubscribed, handleTrackUnsubscribed);
    targetRoom.off(RoomEvent.Disconnected, handleDisconnected);
  }

  function attachExistingAudioTracks(targetRoom) {
    const remoteParticipants = targetRoom?.remoteParticipants;
    if (
      !remoteParticipants ||
      typeof remoteParticipants.values !== "function"
    ) {
      return;
    }
    for (const participant of remoteParticipants.values()) {
      const publications = participant?.audioTrackPublications;
      if (!publications || typeof publications.values !== "function") {
        continue;
      }
      for (const publication of publications.values()) {
        if (publication?.track) {
          attachAudioTrack(publication.track);
        }
      }
    }
  }

  function disconnectRoomSafely(targetRoom) {
    if (!targetRoom || typeof targetRoom.disconnect !== "function") return;
    try {
      Promise.resolve(targetRoom.disconnect(true)).catch(() => {
        // Ignore disconnect teardown errors without logging credentials.
      });
    } catch {
      // Ignore synchronous disconnect errors.
    }
  }

  function stop() {
    if (disposed && !room) return;
    disposed = true;
    intentionalStop = true;
    connected = false;
    const activeRoom = room;
    room = null;
    detachRoomListeners(activeRoom);
    detachAllTracks();
    disconnectRoomSafely(activeRoom);
  }

  async function connect(livekitUrl, livekitToken) {
    if (disposed) return false;
    const normalizedUrl =
      typeof livekitUrl === "string" ? livekitUrl.trim() : "";
    const normalizedToken =
      typeof livekitToken === "string" ? livekitToken.trim() : "";
    if (!normalizedUrl || !normalizedToken) {
      disposed = true;
      onError?.();
      return false;
    }

    let nextRoom;
    try {
      nextRoom = createRoom();
    } catch {
      disposed = true;
      onError?.();
      return false;
    }

    room = nextRoom;
    if (typeof nextRoom.on === "function") {
      nextRoom.on(RoomEvent.TrackSubscribed, handleTrackSubscribed);
      nextRoom.on(RoomEvent.TrackUnsubscribed, handleTrackUnsubscribed);
      nextRoom.on(RoomEvent.Disconnected, handleDisconnected);
    }

    try {
      await nextRoom.connect(normalizedUrl, normalizedToken, {
        autoSubscribe: true,
      });
    } catch {
      if (room === nextRoom) {
        room = null;
      }
      detachRoomListeners(nextRoom);
      detachAllTracks();
      disconnectRoomSafely(nextRoom);
      if (!disposed && !intentionalStop) {
        disposed = true;
        onError?.();
      }
      return false;
    }

    if (disposed || intentionalStop || room !== nextRoom) {
      detachRoomListeners(nextRoom);
      detachAllTracks();
      disconnectRoomSafely(nextRoom);
      return false;
    }

    if (typeof nextRoom.startAudio === "function") {
      try {
        await nextRoom.startAudio();
      } catch {
        // Playback resumes when browser policy permits audio.
      }
    }

    if (disposed || intentionalStop || room !== nextRoom) {
      detachRoomListeners(nextRoom);
      detachAllTracks();
      disconnectRoomSafely(nextRoom);
      return false;
    }

    attachExistingAudioTracks(nextRoom);
    connected = true;
    onConnected?.();
    return true;
  }

  function setMuted(nextMuted) {
    muted = Boolean(nextMuted);
    for (const [track, element] of attachedElementsByTrack.entries()) {
      applyAudioSettings(track, element);
    }
  }

  function setVolume(nextVolume) {
    volume = clampVolume(nextVolume);
    for (const [track, element] of attachedElementsByTrack.entries()) {
      applyAudioSettings(track, element);
    }
  }

  function getState() {
    return {
      connected,
      disposed,
      muted,
      volume,
      attachedTrackCount: attachedElementsByTrack.size,
    };
  }

  return {
    connect,
    stop,
    setMuted,
    setVolume,
    getState,
  };
}
