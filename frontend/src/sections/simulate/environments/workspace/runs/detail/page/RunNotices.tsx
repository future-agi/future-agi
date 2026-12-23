import type { ComponentType } from "react";
import { Alert, Box, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import type {
  CapacityQueueApi,
  RunStopApi,
} from "src/generated/api-contracts/api.schemas";
import { formatQueuePosition, formatWaitDuration } from "../../runs.constants";
import { stopLiveLineOf, stopNoteOf } from "../../runStop";
import LiveStopBannerJs from "../live/LiveStopBanner";
import {
  LIVE_STOP_BANNER_VARIANT,
  resolveStopBannerModel as resolveStopBannerModelJs,
} from "../live/liveStop.constants";
import { LIVE_STAGE_TYPE } from "../live/stageRegistry.constants";
import type { RunIdentity } from "./runPage.types";
import type { useMatchedLiveRun } from "./useMatchedLiveRun";

type BannerContext = {
  runStatus: string | null;
  voice: boolean;
  variant: string;
};

// Their `= null` defaults read as the type `null` from here.
const LiveStopBanner = LiveStopBannerJs as unknown as ComponentType<
  BannerContext & { stop: RunStopApi | null }
>;
const resolveStopBannerModel = resolveStopBannerModelJs as unknown as (
  stop: RunStopApi,
  context: BannerContext,
) => object | null;

/** Why the run is waiting, and how its stop went. */
export default function RunNotices({
  identity,
  live,
  liveViewAllowed,
  matchedLiveRun,
}: {
  // Absent until the run loads.
  identity?: RunIdentity | null;
  live: boolean;
  liveViewAllowed: boolean;
  matchedLiveRun: ReturnType<typeof useMatchedLiveRun>["matchedLiveRun"];
}) {
  const stopNotice = stopNoticeOf(identity, live);
  const stopBannerVariant = live
    ? LIVE_STOP_BANNER_VARIANT.LIVE
    : LIVE_STOP_BANNER_VARIANT.RESULTS;
  const effectiveStop: RunStopApi | null =
    matchedLiveRun?.stop ?? identity?.stop ?? null;
  const effectiveRunStatus: string | null = matchedLiveRun?.status ?? null;
  const effectiveVoice = Boolean(
    identity?.voice ||
      matchedLiveRun?.agent?.type_stage === LIVE_STAGE_TYPE.CALL,
  );
  const hasStopNotice = Boolean(
    effectiveStop &&
      resolveStopBannerModel(effectiveStop, {
        runStatus: effectiveRunStatus,
        voice: effectiveVoice,
        variant: stopBannerVariant,
      }),
  );

  return (
    <>
      {identity?.runState === "waiting_for_capacity" && !stopNotice?.live && (
        <CapacityNotice queue={identity.capacityQueue} />
      )}
      {!liveViewAllowed && stopNotice?.live && (
        <Typography
          data-testid="run-stop-notice"
          sx={{
            mx: 2,
            mt: 1.5,
            px: 1.5,
            py: 1,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
            typography: "s2",
            color: "text.secondary",
            flexShrink: 0,
          }}
        >
          {stopNotice.body}
        </Typography>
      )}
      {!liveViewAllowed && stopNotice && !stopNotice.live && (
        <Alert
          data-testid="run-stop-notice"
          severity={stopNotice.bad ? "warning" : "info"}
          icon={
            <Iconify
              icon={
                stopNotice.bad
                  ? "solar:danger-triangle-linear"
                  : "solar:stop-circle-linear"
              }
              width={14}
            />
          }
          sx={{
            mx: 2,
            mt: 1.5,
            flexShrink: 0,
          }}
        >
          <Typography sx={{ typography: "s2", fontWeight: 600 }}>
            {stopNotice.title}
          </Typography>
          <Typography sx={{ typography: "s2", mt: 0.25 }}>
            {stopNotice.body}
          </Typography>
        </Alert>
      )}

      {liveViewAllowed && hasStopNotice && (
        <Box
          data-testid="run-stop-notice"
          sx={{ mx: 2, mt: 1.5, flexShrink: 0 }}
        >
          <LiveStopBanner
            stop={effectiveStop}
            runStatus={effectiveRunStatus}
            voice={effectiveVoice}
            variant={stopBannerVariant}
          />
        </Box>
      )}
    </>
  );
}

function CapacityNotice({ queue: cq }: { queue: CapacityQueueApi | null }) {
  const posText = formatQueuePosition(cq?.position);
  if (cq?.wait_exceeded === true) {
    const durationText = formatWaitDuration(cq?.max_wait_seconds);
    const prefix = durationText
      ? `Waiting longer than expected (over ${durationText})`
      : "Waiting longer than expected";
    const message = posText
      ? `${prefix} — ${posText}. Your run is still in line and will start automatically when capacity frees up, or you can stop it to cancel.`
      : `${prefix}. Your run is still in line and will start automatically when capacity frees up, or you can stop it to cancel.`;
    return (
      <Alert
        severity="warning"
        data-testid="run-capacity-queue-notice"
        icon={<Iconify icon="solar:clock-circle-linear" width={16} />}
        sx={{ mx: 2, mt: 1.5, flexShrink: 0 }}
      >
        <Box component="span" data-testid="run-capacity-wait-exceeded-notice">
          {message}
        </Box>
      </Alert>
    );
  }
  const message =
    cq?.reason === "org_capacity"
      ? posText
        ? `Waiting for capacity — ${posText} for your organization. Your run will start automatically when a slot frees up.`
        : "Waiting for capacity for your organization. Your run will start automatically when a slot frees up."
      : posText
        ? `Waiting for capacity — ${posText}. Your run will start automatically when a sandbox frees up.`
        : "Waiting for capacity. Your run will start automatically when a sandbox frees up.";
  return (
    <Typography
      data-testid="run-capacity-queue-notice"
      sx={{
        mx: 2,
        mt: 1.5,
        px: 1.5,
        py: 1,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        typography: "s2",
        color: "text.secondary",
        flexShrink: 0,
      }}
    >
      {message}
    </Typography>
  );
}

type StopNotice =
  | { live: true; body: string | null }
  | { live?: false; title: string; body: string; bad: boolean };

function stopNoticeOf(
  identity: RunIdentity | null | undefined,
  live: boolean,
): StopNotice | null {
  const stop = identity?.stop;
  if (!stop) return null;
  const voice = Boolean(identity?.voice);
  if (live) return { live: true, body: stopLiveLineOf(stop, { voice }) };
  const note = stopNoteOf(stop, { voice });
  return note
    ? {
        ...note,
        bad: ["unconfirmed", "cleanup_failed"].includes(stop.status),
      }
    : null;
}
