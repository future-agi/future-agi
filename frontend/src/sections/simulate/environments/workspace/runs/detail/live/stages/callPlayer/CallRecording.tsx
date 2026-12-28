import { useMemo } from "react";
import { Box, Stack, Typography } from "@mui/material";

import MultiTrackAudioPlayer, {
  MemoizedBarsIcon,
} from "src/components/multi-track-audio-player/MultiTrackAudioPlayer";
import type {
  LiveRunSummaryApi,
  LiveTrialRecordingApi,
  LiveTrialRowApi,
} from "src/generated/api-contracts/api.schemas";
import useStereoChannels from "src/hooks/use-stereo-channels";
import {
  CALL_LANE_ID,
  CALL_PLAYER_COPY,
  CALL_TIMELINE_LAYOUT,
} from "../callPlayer.constants";
import type { CallLane } from "./callPlayer.types";
import useCallColors from "./useCallColors";

interface CallRecordingProps {
  run: LiveRunSummaryApi | null;
  trial: LiveTrialRowApi | null;
  recording: LiveTrialRecordingApi | null;
  isTrialFinal: boolean;
  lanes: CallLane[];
  onInstance: (instance: { multitrack: unknown; wavesurfers: unknown }) => void;
}

export default function CallRecording({
  run,
  trial,
  recording,
  isTrialFinal,
  lanes,
  onInstance,
}: CallRecordingProps) {
  const { infoColor, agentColor } = useCallColors();
  const hasSeparateTracks = Boolean(
    recording?.customer_url || recording?.assistant_url,
  );
  const stereoSourceUrl =
    isTrialFinal && !hasSeparateTracks && recording?.stereo_url
      ? recording.stereo_url
      : "";

  const {
    assistantUrl: stereoAssistantUrl,
    customerUrl: stereoCustomerUrl,
    assistantPeaks,
    customerPeaks,
    loading: stereoLoading,
    error: stereoError,
  } = useStereoChannels(
    stereoSourceUrl,
    false,
    run?.agent?.provider || run?.agent?.connector || null,
  );

  const callerLaneLabel =
    lanes.find((lane) => lane.id === CALL_LANE_ID.CALLER)?.label ||
    CALL_PLAYER_COPY.defaultCallerLabel;
  const agentLaneLabel =
    lanes.find((lane) => lane.id === CALL_LANE_ID.AGENT)?.label ||
    CALL_PLAYER_COPY.defaultAgentLabel;

  const recordingTrackUrls = useMemo(() => {
    if (!isTrialFinal || !recording) return [];
    if (hasSeparateTracks) {
      return [
        {
          url: recording.customer_url,
          color: infoColor,
          name: callerLaneLabel,
        },
        {
          url: recording.assistant_url,
          color: agentColor,
          name: agentLaneLabel,
        },
      ].filter((track) => Boolean(track.url));
    }
    if (
      stereoSourceUrl &&
      !stereoError &&
      (stereoCustomerUrl || stereoAssistantUrl)
    ) {
      return [
        {
          url: stereoCustomerUrl,
          color: infoColor,
          name: callerLaneLabel,
          peaks: customerPeaks,
        },
        {
          url: stereoAssistantUrl,
          color: agentColor,
          name: agentLaneLabel,
          peaks: assistantPeaks,
        },
      ].filter((track) => Boolean(track.url));
    }
    const fallbackUrl = recording.combined_url || recording.stereo_url;
    if (fallbackUrl) {
      return [
        {
          url: fallbackUrl,
          color: agentColor,
          name: CALL_PLAYER_COPY.recordingTrackCombined,
        },
      ];
    }
    return [];
  }, [
    isTrialFinal,
    recording,
    hasSeparateTracks,
    stereoSourceUrl,
    stereoError,
    stereoCustomerUrl,
    stereoAssistantUrl,
    customerPeaks,
    assistantPeaks,
    infoColor,
    agentColor,
    callerLaneLabel,
    agentLaneLabel,
  ]);

  const recordingAudioUrls = useMemo(
    () =>
      recording
        ? {
            combined: recording.combined_url || "",
            stereo: recording.stereo_url || "",
            assistant: recording.assistant_url || "",
            customer: recording.customer_url || "",
          }
        : null,
    [recording],
  );

  const isPreparingStereo = Boolean(stereoSourceUrl) && stereoLoading;
  const showRecordingPlayer =
    isTrialFinal && (recordingTrackUrls.length > 0 || isPreparingStereo);

  if (!showRecordingPlayer) return null;

  return (
    <Box
      data-testid="call-recording-player"
      sx={{
        mx: 2.5,
        mt: 1,
        mb: 0.5,
        px: 1.5,
        py: 1,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.neutral",
      }}
    >
      {isPreparingStereo ? (
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="center"
          spacing={1.25}
          sx={{ py: 2 }}
        >
          <MemoizedBarsIcon />
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {CALL_PLAYER_COPY.recordingPreparingStereo}
          </Typography>
        </Stack>
      ) : (
        <MultiTrackAudioPlayer
          trackUrls={recordingTrackUrls}
          audioUrls={recordingAudioUrls}
          id={trial?.call_execution_id || trial?.scenario_key || "call"}
          height={CALL_TIMELINE_LAYOUT.RECORDING_TRACK_HEIGHT}
          allowDownload
          onInstance={onInstance}
        />
      )}
    </Box>
  );
}
