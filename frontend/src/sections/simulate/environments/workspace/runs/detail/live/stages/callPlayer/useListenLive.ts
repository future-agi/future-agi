import { useCallback, useContext, useEffect, useRef, useState } from "react";
import { QueryClientContext } from "@tanstack/react-query";

import { liveTrialEvidenceKey } from "src/api/simulate-environments/liveRun";
import {
  LIVE_LISTEN_UNAVAILABLE_REASON,
  isTerminalLiveRunStatus,
} from "src/api/simulate-environments/liveRun.constants";
import type {
  LiveRunListenCapabilityApi,
  LiveRunSummaryApi,
  LiveTrialEvidenceResponseApi,
  LiveTrialRowApi,
} from "src/generated/api-contracts/api.schemas";
import { computeEstimatedServerNowMs, parseIsoMs } from "../../liveRunTiming";
import { LISTEN_LIVE_STATUS } from "../callPlayer.constants";
import {
  isListenCapabilityExpiredAt,
  parseListenExpiresAtMs,
  readListenSource,
} from "./listenLive";
import useListenAudio from "./useListenAudio";

const MAX_LISTEN_EXPIRY_TIMEOUT_MS = 2147483647;
const LISTEN_REFRESH_MIN_INTERVAL_MS = 30000;

// `supported` is read here but is not in the API contract.
type ListenCapability = LiveRunListenCapabilityApi & { supported?: boolean };

export interface ListenLiveOptions {
  run: LiveRunSummaryApi | null;
  trial: LiveTrialRowApi | null;
  trialKey: string;
  evidence: LiveTrialEvidenceResponseApi | null;
  isCallLive: boolean;
  serverNow: string | null;
}

export default function useListenLive({
  run,
  trial,
  trialKey,
  evidence,
  isCallLive,
  serverNow,
}: ListenLiveOptions) {
  const queryClient = useContext(QueryClientContext);
  const [listenExpiryTick, setListenExpiryTick] = useState(0);

  const refreshedExpiredListenRef = useRef<string | null>(null);
  const lastExpiredListenRefreshAtRef = useRef(new Map<string, number>());
  const clockAnchorRef = useRef<{
    serverNowKey: string | null;
    serverMs: number | null;
    clientMs: number | null;
  }>({
    serverNowKey: null,
    serverMs: null,
    clientMs: null,
  });

  if (serverNow == null) {
    if (clockAnchorRef.current.serverNowKey !== null) {
      clockAnchorRef.current = {
        serverNowKey: null,
        serverMs: null,
        clientMs: null,
      };
    }
  } else if (serverNow !== clockAnchorRef.current.serverNowKey) {
    const parsedServerNowMs = parseIsoMs(serverNow);
    if (parsedServerNowMs != null) {
      clockAnchorRef.current = {
        serverNowKey: serverNow,
        serverMs: parsedServerNowMs,
        clientMs: Date.now(),
      };
    }
  }

  const getEstimatedServerNowMs = useCallback(
    () =>
      computeEstimatedServerNowMs({
        serverNow,
        anchorServerMs: clockAnchorRef.current.serverMs,
        anchorClientMs: clockAnchorRef.current.clientMs,
        clientNowMs: Date.now(),
      }),
    [serverNow],
  );

  const isRunTerminal = isTerminalLiveRunStatus(run?.status);
  const listenConfig = evidence?.listen ?? null;
  const {
    mode: activeListenMode,
    url: rawListenUrl,
    livekitUrl: rawLivekitUrl,
    livekitToken: rawLivekitToken,
  } = readListenSource(run, listenConfig);

  const listenCapability: ListenCapability | undefined = run?.listen_live;
  const canKeepListenSession = Boolean(
    isCallLive &&
      !isRunTerminal &&
      listenCapability?.supported !== false &&
      listenConfig?.available,
  );
  const {
    listenStatus,
    listenMuted,
    startLiveListen,
    stopLiveListen,
    toggleListenMute,
  } = useListenAudio({ trialKey, canKeepListenSession });

  useEffect(() => {
    refreshedExpiredListenRef.current = null;
  }, [trialKey]);

  const isListeningActive =
    listenStatus === LISTEN_LIVE_STATUS.LISTENING ||
    listenStatus === LISTEN_LIVE_STATUS.CONNECTING;

  const rawListenExpiresAt = listenConfig?.expires_at ?? null;
  const listenExpiresAtMs = parseListenExpiresAtMs(rawListenExpiresAt);
  const estimatedServerNowMs = getEstimatedServerNowMs();
  const isListenExpired =
    listenExpiryTick >= 0 &&
    isListenCapabilityExpiredAt(rawListenExpiresAt, estimatedServerNowMs);

  const canStartListenLive = Boolean(
    canKeepListenSession && !isListenExpired && activeListenMode !== null,
  );

  const requestExpiredListenRefresh = useCallback(
    (expiredMarker: string | null) => {
      if (!queryClient || !isCallLive || isRunTerminal) return;
      const executionId = run?.test_execution_id;
      const callExecutionId = trial?.call_execution_id;
      if (!executionId || !callExecutionId) return;
      const refreshKey = `${trialKey}:${String(expiredMarker ?? "")}`;
      if (refreshedExpiredListenRef.current === refreshKey) return;
      const nowMs = Date.now();
      const lastRefreshMs = lastExpiredListenRefreshAtRef.current.get(trialKey);
      if (
        lastRefreshMs != null &&
        nowMs - lastRefreshMs < LISTEN_REFRESH_MIN_INTERVAL_MS
      ) {
        return;
      }
      refreshedExpiredListenRef.current = refreshKey;
      lastExpiredListenRefreshAtRef.current.set(trialKey, nowMs);
      queryClient.invalidateQueries({
        queryKey: liveTrialEvidenceKey(executionId, callExecutionId),
      });
    },
    [
      isCallLive,
      isRunTerminal,
      queryClient,
      run?.test_execution_id,
      trial?.call_execution_id,
      trialKey,
    ],
  );

  useEffect(() => {
    if (
      !isCallLive ||
      isRunTerminal ||
      !listenConfig?.available ||
      isListeningActive
    ) {
      return undefined;
    }
    if (isListenExpired) {
      requestExpiredListenRefresh(rawListenExpiresAt);
      return undefined;
    }
    if (listenExpiresAtMs === null || Number.isNaN(listenExpiresAtMs)) {
      return undefined;
    }
    const remainingMs = listenExpiresAtMs - getEstimatedServerNowMs();
    if (remainingMs <= 0) {
      setListenExpiryTick((tick) => tick + 1);
      requestExpiredListenRefresh(rawListenExpiresAt);
      return undefined;
    }
    const timeoutId = setTimeout(
      () => {
        setListenExpiryTick((tick) => tick + 1);
      },
      Math.min(remainingMs, MAX_LISTEN_EXPIRY_TIMEOUT_MS),
    );
    return () => clearTimeout(timeoutId);
  }, [
    getEstimatedServerNowMs,
    isCallLive,
    isListenExpired,
    isListeningActive,
    isRunTerminal,
    listenConfig?.available,
    listenExpiresAtMs,
    rawListenExpiresAt,
    requestExpiredListenRefresh,
  ]);

  const toggleListenLive = useCallback(() => {
    if (
      listenStatus === LISTEN_LIVE_STATUS.LISTENING ||
      listenStatus === LISTEN_LIVE_STATUS.CONNECTING
    ) {
      stopLiveListen();
      return;
    }
    if (!canStartListenLive || !activeListenMode) return;
    if (
      isListenCapabilityExpiredAt(rawListenExpiresAt, getEstimatedServerNowMs())
    ) {
      setListenExpiryTick((tick) => tick + 1);
      requestExpiredListenRefresh(rawListenExpiresAt);
      return;
    }

    startLiveListen({
      mode: activeListenMode,
      url: rawListenUrl,
      livekitUrl: rawLivekitUrl,
      livekitToken: rawLivekitToken,
    });
  }, [
    activeListenMode,
    canStartListenLive,
    getEstimatedServerNowMs,
    listenStatus,
    rawListenExpiresAt,
    rawListenUrl,
    rawLivekitToken,
    rawLivekitUrl,
    requestExpiredListenRefresh,
    startLiveListen,
    stopLiveListen,
  ]);

  const isListenExpiredReason =
    isListenExpired ||
    listenConfig?.reason === LIVE_LISTEN_UNAVAILABLE_REASON.EXPIRED;

  return {
    listenStatus,
    listenMuted,
    isListeningActive,
    canStartListenLive,
    isListenExpiredReason,
    toggleListenLive,
    toggleListenMute,
  };
}

export type ListenLive = ReturnType<typeof useListenLive>;
