import type {
  LiveRunSummaryApi,
  LiveTrialListenApi,
} from "src/generated/api-contracts/api.schemas";

import { LIVE_AGENT_CONNECTOR } from "../../stageRegistry.constants";
import { LISTEN_LIVE_MODE } from "../callPlayer.constants";

export type ListenMode =
  (typeof LISTEN_LIVE_MODE)[keyof typeof LISTEN_LIVE_MODE];

export interface ListenSource {
  mode: ListenMode | null;
  url: string | null;
  livekitUrl: string | null;
  livekitToken: string | null;
}

export function parseListenExpiresAtMs(expiresAt: string | null | undefined) {
  if (expiresAt == null || expiresAt === "") return null;
  if (typeof expiresAt !== "string") return Number.NaN;
  const trimmed = expiresAt.trim();
  if (!trimmed) return null;
  return Date.parse(trimmed);
}

export function isListenCapabilityExpiredAt(
  expiresAt: string | null | undefined,
  nowMs = Date.now(),
) {
  const expiresAtMs = parseListenExpiresAtMs(expiresAt);
  if (expiresAtMs === null) return false;
  if (Number.isNaN(expiresAtMs)) return true;
  return nowMs >= expiresAtMs;
}

export function decodeInt16PcmToFloat32(arrayBuffer: ArrayBuffer) {
  const int16Samples = new Int16Array(arrayBuffer);
  const float32Samples = new Float32Array(int16Samples.length);
  for (let index = 0; index < int16Samples.length; index += 1) {
    float32Samples[index] = int16Samples[index] / 32768;
  }
  return float32Samples;
}

export function readListenSource(
  run: LiveRunSummaryApi | null,
  listenConfig: LiveTrialListenApi | null,
): ListenSource {
  const hasExplicitNonVapiAgent = Boolean(
    run?.agent &&
      run.agent.connector !== LIVE_AGENT_CONNECTOR.VAPI &&
      run.agent.provider !== LIVE_AGENT_CONNECTOR.VAPI,
  );
  const rawListenMode =
    typeof listenConfig?.mode === "string" &&
    listenConfig.mode.trim().length > 0
      ? listenConfig.mode.trim().toLowerCase()
      : null;
  const rawListenUrl =
    typeof listenConfig?.url === "string" && listenConfig.url.trim().length > 0
      ? listenConfig.url.trim()
      : null;
  const rawLivekitUrl =
    typeof listenConfig?.livekit_url === "string" &&
    listenConfig.livekit_url.trim().length > 0
      ? listenConfig.livekit_url.trim()
      : null;
  const rawLivekitToken =
    typeof listenConfig?.livekit_token === "string" &&
    listenConfig.livekit_token.trim().length > 0
      ? listenConfig.livekit_token.trim()
      : null;

  const isLivekitListenReady = Boolean(
    rawListenMode === LISTEN_LIVE_MODE.LIVEKIT &&
      rawLivekitUrl &&
      rawLivekitToken,
  );
  const isVapiWsListenReady = Boolean(
    !hasExplicitNonVapiAgent &&
      (rawListenMode === null || rawListenMode === LISTEN_LIVE_MODE.VAPI_WS) &&
      rawListenUrl,
  );
  const activeListenMode = isLivekitListenReady
    ? LISTEN_LIVE_MODE.LIVEKIT
    : isVapiWsListenReady
      ? LISTEN_LIVE_MODE.VAPI_WS
      : null;

  return {
    mode: activeListenMode,
    url: rawListenUrl,
    livekitUrl: rawLivekitUrl,
    livekitToken: rawLivekitToken,
  };
}
