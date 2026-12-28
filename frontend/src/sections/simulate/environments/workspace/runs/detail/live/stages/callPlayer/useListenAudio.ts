import { useCallback, useEffect, useRef, useState } from "react";

import { LISTEN_LIVE_MODE, LISTEN_LIVE_STATUS } from "../callPlayer.constants";
import { createLivekitListenClient } from "../livekitListenClient";
import { decodeInt16PcmToFloat32, type ListenSource } from "./listenLive";

const VAPI_PCM_SAMPLE_RATE = 16000;

export type ListenStatus =
  (typeof LISTEN_LIVE_STATUS)[keyof typeof LISTEN_LIVE_STATUS];

type WebkitWindow = Window & { webkitAudioContext?: typeof AudioContext };

interface ListenAudioOptions {
  trialKey: string;
  canKeepListenSession: boolean;
}

export default function useListenAudio({
  trialKey,
  canKeepListenSession,
}: ListenAudioOptions) {
  const [listenStatus, setListenStatus] = useState<ListenStatus>(
    LISTEN_LIVE_STATUS.IDLE,
  );
  const [listenMuted, setListenMuted] = useState(false);

  const listenSocketRef = useRef<WebSocket | null>(null);
  const livekitClientRef = useRef<ReturnType<
    typeof createLivekitListenClient
  > | null>(null);
  const audioContextRef = useRef<AudioContext | null>(null);
  const audioGainRef = useRef<GainNode | null>(null);
  const listenMutedRef = useRef(false);
  const nextPcmTimeRef = useRef(0);

  const stopLiveListen = useCallback(() => {
    if (livekitClientRef.current) {
      const client = livekitClientRef.current;
      livekitClientRef.current = null;
      client.stop();
    }
    if (listenSocketRef.current) {
      const socket = listenSocketRef.current;
      listenSocketRef.current = null;
      socket.onopen = null;
      socket.onmessage = null;
      socket.onerror = null;
      socket.onclose = null;
      try {
        socket.close();
      } catch {
        // Ignore already-closed WebSocket teardown errors.
      }
    }
    if (audioContextRef.current) {
      const audioContext = audioContextRef.current;
      audioContextRef.current = null;
      audioGainRef.current = null;
      nextPcmTimeRef.current = 0;
      try {
        audioContext.close();
      } catch {
        // Ignore AudioContext close errors.
      }
    }
    listenMutedRef.current = false;
    setListenMuted(false);
    setListenStatus(LISTEN_LIVE_STATUS.IDLE);
  }, []);

  useEffect(() => {
    stopLiveListen();
  }, [trialKey, stopLiveListen]);

  useEffect(() => () => stopLiveListen(), [stopLiveListen]);

  useEffect(() => {
    if (
      !canKeepListenSession &&
      (listenSocketRef.current || livekitClientRef.current)
    ) {
      stopLiveListen();
    }
  }, [canKeepListenSession, stopLiveListen]);

  const toggleListenMute = useCallback(() => {
    const nextMuted = !listenMutedRef.current;
    listenMutedRef.current = nextMuted;
    setListenMuted(nextMuted);
    livekitClientRef.current?.setMuted(nextMuted);
    if (audioGainRef.current?.gain) {
      audioGainRef.current.gain.value = nextMuted ? 0 : 1;
    }
  }, []);

  const startLiveListen = useCallback(
    ({
      mode: activeListenMode,
      url: rawListenUrl,
      livekitUrl: rawLivekitUrl,
      livekitToken: rawLivekitToken,
    }: ListenSource) => {
      if (activeListenMode === LISTEN_LIVE_MODE.LIVEKIT) {
        if (!rawLivekitUrl || !rawLivekitToken) return;
        setListenStatus(LISTEN_LIVE_STATUS.CONNECTING);
        const client = createLivekitListenClient({
          initialMuted: listenMutedRef.current,
          onConnected: () => {
            if (livekitClientRef.current !== client) return;
            setListenStatus(LISTEN_LIVE_STATUS.LISTENING);
          },
          onDisconnected: () => {
            if (livekitClientRef.current !== client) return;
            stopLiveListen();
            setListenStatus(LISTEN_LIVE_STATUS.ERROR);
          },
          onError: () => {
            if (livekitClientRef.current !== client) return;
            stopLiveListen();
            setListenStatus(LISTEN_LIVE_STATUS.ERROR);
          },
        });
        livekitClientRef.current = client;
        client.connect(rawLivekitUrl, rawLivekitToken);
        return;
      }

      if (!rawListenUrl) return;

      const WebSocketImpl =
        typeof window !== "undefined" ? window.WebSocket : undefined;
      const AudioContextImpl =
        typeof window !== "undefined"
          ? window.AudioContext || (window as WebkitWindow).webkitAudioContext
          : undefined;
      if (
        typeof WebSocketImpl !== "function" ||
        typeof AudioContextImpl !== "function"
      ) {
        setListenStatus(LISTEN_LIVE_STATUS.ERROR);
        return;
      }

      let audioContext: AudioContext | undefined;
      let gainNode: GainNode | null = null;
      try {
        audioContext = new AudioContextImpl({
          sampleRate: VAPI_PCM_SAMPLE_RATE,
        });
        if (typeof audioContext.createGain === "function") {
          gainNode = audioContext.createGain();
          gainNode.gain.value = listenMutedRef.current ? 0 : 1;
          gainNode.connect(audioContext.destination);
        }
      } catch {
        if (audioContext && typeof audioContext.close === "function") {
          try {
            audioContext.close();
          } catch {
            // Ignore AudioContext cleanup errors on failed setup.
          }
        }
        setListenStatus(LISTEN_LIVE_STATUS.ERROR);
        return;
      }

      setListenStatus(LISTEN_LIVE_STATUS.CONNECTING);
      let socket: WebSocket;
      try {
        socket = new WebSocketImpl(rawListenUrl);
      } catch {
        try {
          audioContext.close?.();
        } catch {
          // Ignore AudioContext close errors.
        }
        setListenStatus(LISTEN_LIVE_STATUS.ERROR);
        return;
      }

      audioContextRef.current = audioContext;
      audioGainRef.current = gainNode;
      nextPcmTimeRef.current = audioContext.currentTime ?? 0;
      socket.binaryType = "arraybuffer";
      listenSocketRef.current = socket;

      socket.onopen = () => {
        if (listenSocketRef.current !== socket) return;
        setListenStatus(LISTEN_LIVE_STATUS.LISTENING);
      };

      socket.onmessage = (event) => {
        if (listenSocketRef.current !== socket) return;
        const audioContext = audioContextRef.current;
        if (!audioContext || !(event.data instanceof ArrayBuffer)) return;
        try {
          const samples = decodeInt16PcmToFloat32(event.data);
          if (samples.length === 0) return;
          const audioBuffer = audioContext.createBuffer(
            1,
            samples.length,
            audioContext.sampleRate || VAPI_PCM_SAMPLE_RATE,
          );
          audioBuffer.copyToChannel(samples, 0);
          const sourceNode = audioContext.createBufferSource();
          sourceNode.buffer = audioBuffer;
          sourceNode.connect(audioGainRef.current || audioContext.destination);
          const startAt = Math.max(
            audioContext.currentTime,
            nextPcmTimeRef.current,
          );
          sourceNode.start(startAt);
          nextPcmTimeRef.current = startAt + audioBuffer.duration;
        } catch {
          // Ignore malformed PCM frames without logging capability URLs.
        }
      };

      socket.onerror = () => {
        if (listenSocketRef.current !== socket) return;
        stopLiveListen();
        setListenStatus(LISTEN_LIVE_STATUS.ERROR);
      };

      socket.onclose = () => {
        if (listenSocketRef.current !== socket) return;
        stopLiveListen();
      };
    },
    [stopLiveListen],
  );

  return {
    listenStatus,
    listenMuted,
    startLiveListen,
    stopLiveListen,
    toggleListenMute,
  };
}
