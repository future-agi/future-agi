import React, { memo, useMemo, useCallback, useEffect } from "react";
import RecordingAttachmentPlayer from "src/components/attachments/RecordingAttachmentPlayer";
import AttachmentStatus from "src/components/attachments/AttachmentStatus";
import { Box, Stack, Typography } from "@mui/material";
import PropTypes from "prop-types";
import { AudioPlaybackProvider } from "src/components/custom-audio/context-provider/AudioPlaybackContext";
import CustomAudioPlayer from "src/components/custom-audio/CustomAudioPlayer";
import AudioDownloadButton from "../AudioDownloadButton";
import MultiTrackAudioPlayer, {
  MemoizedBarsIcon,
} from "src/components/multi-track-audio-player/MultiTrackAudioPlayer";
import Iconify from "src/components/iconify";
import LoadingStateComponent from "src/components/CallLogsDetailDrawer/LoadingStateComponent";
import { getLoadingStateWithRespectiveStatus } from "../common";
import { normalizeRecordings } from "src/utils/utils";
import { hasCallRecording } from "./callRecording";
import useStereoChannels from "src/hooks/use-stereo-channels";
import RecordingFailure from "src/components/multi-track-audio-player/RecordingFailure";
import { UNAVAILABLE } from "src/components/multi-track-audio-player/failureVariants";
import useSpeakerColors from "src/components/VoiceDetailDrawerV2/useSpeakerColors";

// A reserved attachment reference, not a fetchable URL.
const isAttachmentUri = (value) =>
  typeof value === "string" && /^\s*fi-attachment:/i.test(value);

const isUpdatedWithinTwoMinutes = (timestamp) => {
  if (!timestamp) return false;

  return Date.now() - new Date(timestamp).getTime() < 2 * 60 * 1000;
};

/**
 * Single audio bar for a call that has exactly one mixed track. Keyed on the
 * recording shape rather than the provider, so every provider that returns one
 * URL renders identically.
 */
export const SingleTrackPlayer = ({ url, onInstance }) => {
  // Publish the one wavesurfer in the same shape the multi-track player uses,
  // so the transcript can follow and seek a mixed-only recording too.
  const handleReady = useCallback(
    (instance) => {
      if (!instance) return;
      onInstance?.({ multitrack: instance, wavesurfers: [instance] });
    },
    [onInstance],
  );
  // Withdraw it when the URL changes or the bar unmounts.
  useEffect(
    () => () => onInstance?.({ multitrack: null, wavesurfers: [] }),
    [url, onInstance],
  );
  if (isAttachmentUri(url)) return <AttachmentStatus />;
  return (
    <Stack
      height={50}
      width="100%"
      justifyContent="center"
      alignItems="center"
      direction="row"
    >
      <AudioPlaybackProvider>
        <CustomAudioPlayer
          audioData={{ url }}
          onAudioReady={handleReady}
          customLoaderComponent={
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                gap: 1.5,
                width: "100%",
              }}
            >
              <Iconify icon="svg-spinners:bars-scale" width={20} height={20} />
              <Typography typography="s1" fontWeight="fontWeightMedium">
                Painting sound waves...
              </Typography>
            </Box>
          }
        />
      </AudioPlaybackProvider>
      <AudioDownloadButton
        audioUrls={{ mono: url, stereo: "", assistant: "", customer: "" }}
        singleTrack
        size="small"
        sx={{
          minWidth: "32px",
          mr: 1,
          borderRadius: "4px",
          bgcolor: "background.paper",
        }}
      />
    </Stack>
  );
};

SingleTrackPlayer.propTypes = {
  url: PropTypes.string,
  onInstance: PropTypes.func,
};

/**
 * Renders MultiTrackAudioPlayer using stereo channel splitting when a stereo
 * URL is available. Falls back to separate mono assistant/customer URLs, or one
 * combined track. Standalone mixed recordings keep the single-track bar; callers
 * using onInstance get the synchronized player even with only one track.
 */
export const StereoMultiTrackPlayer = (props) => {
  // A reserved attachment reference must never reach the legacy stereo split,
  // decode or download paths, so check before any of their hooks run.
  const values = Object.values(props.recordings || {});
  if (values.some(isAttachmentUri)) return <AttachmentStatus />;
  return <LegacyStereoMultiTrackPlayer {...props} />;
};

const LegacyStereoMultiTrackPlayer = ({
  recordings,
  id,
  height = 70,
  onInstance,
  isInbound = false,
  provider = null,
}) => {
  // Same speaker colours as the transcript and talk ratio bar.
  const speakerColors = useSpeakerColors();
  const assistantColor = speakerColors.assistant;
  const customerColor = speakerColors.user;

  const {
    assistantUrl: stereoAssistant,
    customerUrl: stereoCustomer,
    loading: stereoLoading,
    error: stereoError,
  } = useStereoChannels(
    recordings?.stereo || "",
    isInbound,
    provider,
    recordings?.stereoChannels,
  );

  // Use stereo-split channels when available, fall back to separate mono files
  const useStereo =
    recordings?.stereo && !stereoError && (stereoLoading || stereoAssistant);

  const assistantUrl = useStereo ? stereoAssistant : recordings?.assistant;
  const customerUrl = useStereo ? stereoCustomer : recordings?.customer;

  // A mixed recording has one playable track, not separate speaker channels.
  const combinedUrl = recordings?.combined;
  const combinedOnly =
    !useStereo && !assistantUrl && !customerUrl && Boolean(combinedUrl);

  const trackUrls = useMemo(
    () =>
      combinedOnly
        ? [{ url: combinedUrl, color: assistantColor, name: "Combined Audio" }]
        : [
            {
              url: customerUrl,
              color: customerColor,
              name: "Customer Audio",
            },
            {
              url: assistantUrl,
              color: assistantColor,
              name: "Assistant Audio",
            },
          ],
    [
      combinedOnly,
      combinedUrl,
      customerUrl,
      assistantUrl,
      customerColor,
      assistantColor,
    ],
  );

  // Observe's bridge needs the instance for transcript seeks and playback time.
  // Keep the standalone bar only when no synchronization callback is requested.
  if (combinedOnly && !onInstance) {
    return <SingleTrackPlayer url={combinedUrl} />;
  }

  // The stereo split was the only source and it failed (403, CORS, decode),
  // or produced nothing: no track has a URL, so the multi-track player would
  // wait on them forever.
  if (!combinedOnly && !useStereo && !assistantUrl && !customerUrl) {
    return (
      <Box sx={{ position: "relative", height: height * 2 + 20 }}>
        <RecordingFailure variant={UNAVAILABLE} />
      </Box>
    );
  }

  if (useStereo && stereoLoading) {
    return (
      <Box
        sx={{
          minHeight: height * 2 + 20,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          gap: 1.5,
        }}
      >
        <MemoizedBarsIcon />
        <Typography typography="s1" fontWeight="fontWeightMedium">
          Painting sound waves...
        </Typography>
      </Box>
    );
  }

  return (
    <MultiTrackAudioPlayer
      trackUrls={trackUrls}
      audioUrls={recordings}
      id={id}
      height={height}
      onInstance={onInstance}
    />
  );
};

StereoMultiTrackPlayer.propTypes = {
  recordings: PropTypes.object,
  id: PropTypes.string,
  height: PropTypes.number,
  onInstance: PropTypes.func,
  isInbound: PropTypes.bool,
  provider: PropTypes.string,
};

LegacyStereoMultiTrackPlayer.propTypes = StereoMultiTrackPlayer.propTypes;

/**
 * A call with nothing recorded, in Observe and Simulate alike. The end reason
 * is shown on its own line, and only when there is one: it says how the call
 * ended, not why there is no recording.
 */
const NoRecordingMessage = ({ endedReason }) => (
  <Stack
    justifyContent="center"
    alignItems="center"
    minHeight={200}
    width="100%"
    gap={0.5}
  >
    <Typography typography="s2_1">No recording for this call</Typography>
    {endedReason ? (
      <Typography typography="s2_1" color="text.secondary">
        {`Call ended: ${endedReason}`}
      </Typography>
    ) : null}
  </Stack>
);

NoRecordingMessage.propTypes = {
  endedReason: PropTypes.string,
};

const AudioPlayerCustom = ({ data, onInstance, recordingVariant }) => {
  // Once the response carries the recording_attachment key at all, the
  // attachment player owns the recording: null, malformed, pending, hidden
  // and deleted projections never fall back to the legacy URLs.
  if (data && Object.hasOwn(data, "recording_attachment")) {
    return (
      <RecordingAttachmentPlayer
        variant={recordingVariant}
        projectId={data.project_id}
        attachment={data.recording_attachment}
        onInstance={onInstance}
      />
    );
  }
  const { isCallInProgress, message: loadingMessage } =
    getLoadingStateWithRespectiveStatus(
      data?.status,
      data?.simulation_call_type,
    );

  const isProjectModule = data?.module === "project";
  const isInbound =
    (
      data?.call_metadata?.call_direction ||
      data?.call_type ||
      ""
    ).toLowerCase() === "inbound";
  const provider = data?.provider || data?.call_metadata?.provider || null;
  if (isCallInProgress) {
    return (
      <Box sx={{ height: 200 }}>
        <LoadingStateComponent message={loadingMessage} />
      </Box>
    );
  }
  if (isProjectModule) {
    if (!data?.recording_available) {
      return <NoRecordingMessage endedReason={data?.ended_reason} />;
    }

    // Normalize recordings to flat format for project module
    const normalizedRecordings = normalizeRecordings(data?.recording);
    // The drawer only mounts this once the detail response has arrived, so a
    // call that still has no URL here has none to play.
    if (!hasCallRecording(data)) {
      return (
        <Box sx={{ position: "relative", height: 200 }}>
          <RecordingFailure variant={UNAVAILABLE} />
        </Box>
      );
    }
    return (
      <StereoMultiTrackPlayer
        recordings={normalizedRecordings}
        id={data?.id}
        onInstance={onInstance}
        isInbound={isInbound}
        provider={provider}
      />
    );
  }

  // Normalize recordings structure to flat format: {stereo, combined, assistant, customer}
  const recordings = normalizeRecordings({
    ...(data?.recordings || {}),
    // Keep the player resilient to older/detail responses that expose only
    // the canonical audio_url field.
    combined:
      data?.recordings?.combined || data?.audio_url || data?.audioUrl || "",
  });
  const hasRecordingData = hasCallRecording(data);

  if (
    data?.status === "completed" &&
    !hasRecordingData &&
    isUpdatedWithinTwoMinutes(data?.timestamp)
  ) {
    return (
      <Box sx={{ height: 200 }}>
        <LoadingStateComponent
          status="fetching"
          message={"Fetching the recording"}
        />
      </Box>
    );
  }

  // Show player if we have audioUrl OR recordings data available
  if (hasRecordingData) {
    return (
      <StereoMultiTrackPlayer
        recordings={recordings}
        id={data?.id}
        onInstance={onInstance}
        isInbound={isInbound}
        provider={provider}
      />
    );
  }

  return (
    <Box
      justifyContent="center"
      alignItems="center"
      display="flex"
      flex={1}
      minHeight={200}
    >
      <NoRecordingMessage endedReason={data?.ended_reason} />
    </Box>
  );
};

AudioPlayerCustom.propTypes = {
  data: PropTypes.object,
  onInstance: PropTypes.func,
  recordingVariant: PropTypes.oneOf(["voice", "trace"]),
};

const areRecordingPropsEqual = (prev, next) => {
  // Never skip re-render when a caller uses the onInstance callback — that
  // prop is the audio-sync bridge and must always propagate down.
  if (prev.onInstance !== next.onInstance) return false;
  if (prev.recordingVariant !== next.recordingVariant) return false;
  const p = prev.data;
  const n = next.data;
  return (
    p?.status === n?.status &&
    p?.simulation_call_type === n?.simulation_call_type &&
    p?.module === n?.module &&
    p?.recording_available === n?.recording_available &&
    // Gaining or losing the key switches renderer, even if the value is null.
    Object.hasOwn(p || {}, "recording_attachment") ===
      Object.hasOwn(n || {}, "recording_attachment") &&
    p?.recording_attachment === n?.recording_attachment &&
    p?.project_id === n?.project_id &&
    p?.ended_reason === n?.ended_reason &&
    p?.call_metadata?.provider === n?.call_metadata?.provider &&
    p?.recording_url === n?.recording_url &&
    p?.recording === n?.recording &&
    p?.recordings === n?.recordings &&
    p?.audio_url === n?.audio_url &&
    p?.id === n?.id &&
    p?.timestamp === n?.timestamp
  );
};
//Avoid re-rendering while change in other data other than data of this component
export default memo(AudioPlayerCustom, areRecordingPropsEqual);
