// An audio value in a grid cell: ▶ + MiniWaveform + duration. The ▶ always
// shows (quiet at rest, like every other player in the app); with no peaks
// to draw, a progress track of the waveform's width stands in (it fills as
// the audio plays) instead of a flat dashed line. Plays on click only, never on hover; one audio at a time app-wide
// through audioBus; leaving the page (unmount) stops it.
import React, { useCallback, useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, IconButton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { NUM_SX } from "src/sections/common/format/fmt";
import { claimAudio, releaseAudio } from "./audioBus";
import {
  detachAudio,
  finiteDurationMs,
  isHttpUrl,
  probeAudioMetadata,
} from "./audioCellMedia";
import { clockOf } from "./mediaModel";
import MiniWaveform, { barsOf } from "./MiniWaveform";

let seq = 0;

export default function AudioCellPlayer({
  mediaRef,
  width = 80,
  dense = false,
}) {
  const url = mediaRef?.url ?? "";
  const initialDurationMs = finiteDurationMs(mediaRef?.duration_ms);

  const idRef = useRef(null);
  if (!idRef.current) {
    seq += 1;
    idRef.current = `audio-cell-${seq}`;
  }
  const mountedRef = useRef(true);
  const audioRef = useRef(null);
  const audioCleanupRef = useRef(null);
  const blobUrlRef = useRef(null);
  const blobPromiseRef = useRef(null);
  const abortRef = useRef(null);
  const playbackFallbackRef = useRef(false);
  const wantPlayRef = useRef(false);

  const [playing, setPlaying] = useState(false);
  const [progress, setProgress] = useState(0);
  const [failedUrl, setFailedUrl] = useState(null);
  const [probed, setProbed] = useState({ url: null, ms: null });

  const failed = failedUrl === url;
  const hasPeaks = barsOf(mediaRef?.peaks, 1).length > 0;
  const durationMs =
    initialDurationMs ?? (probed.url === url ? probed.ms : null);

  const resolveBlobUrl = useCallback(() => {
    if (blobUrlRef.current) return Promise.resolve(blobUrlRef.current);
    if (blobPromiseRef.current) return blobPromiseRef.current;
    if (!isHttpUrl(url)) return Promise.resolve(null);

    const controller = new AbortController();
    abortRef.current = controller;

    const promise = fetch(url, { signal: controller.signal })
      .then((response) => {
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return response.blob();
      })
      .then((blob) => {
        if (controller.signal.aborted || !mountedRef.current) return null;
        const objectUrl = URL.createObjectURL(blob);
        blobUrlRef.current = objectUrl;
        return objectUrl;
      })
      .catch(() => null)
      .finally(() => {
        if (abortRef.current === controller) abortRef.current = null;
        if (blobPromiseRef.current === promise) blobPromiseRef.current = null;
      });

    blobPromiseRef.current = promise;
    return promise;
  }, [url]);

  // External browser resources: active Audio element, audioBus claim,
  // in-flight fallback fetch, and any created Blob object URL.
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      wantPlayRef.current = false;
      audioCleanupRef.current?.();
      audioCleanupRef.current = null;
      audioRef.current = null;
      playbackFallbackRef.current = false;
      releaseAudio(idRef.current);
      abortRef.current?.abort();
      abortRef.current = null;
      blobPromiseRef.current = null;
      if (blobUrlRef.current) {
        URL.revokeObjectURL(blobUrlRef.current);
        blobUrlRef.current = null;
      }
    };
  }, [url]);

  // External HTMLAudioElement metadata probe when mediaRef has no duration_ms.
  useEffect(() => {
    if (!url || initialDurationMs != null) return undefined;
    return probeAudioMetadata({
      url,
      getBlobUrl: () => blobUrlRef.current,
      resolveBlobUrl,
      onDuration: (ms) => setProbed({ url, ms }),
    });
  }, [url, initialDurationMs, resolveBlobUrl]);

  const stop = () => {
    wantPlayRef.current = false;
    audioRef.current?.pause();
    setPlaying(false);
  };

  const startPlayback = (audio, triggerFallback) => {
    Promise.resolve(audio.play())
      .then(() => {
        if (
          !mountedRef.current ||
          !wantPlayRef.current ||
          audioRef.current !== audio
        ) {
          audio.pause();
          return;
        }
        setPlaying(true);
      })
      .catch((error) => {
        if (
          !mountedRef.current ||
          !wantPlayRef.current ||
          audioRef.current !== audio
        ) {
          return;
        }
        if (
          error?.name !== "NotAllowedError" &&
          !playbackFallbackRef.current &&
          isHttpUrl(url)
        ) {
          triggerFallback(audio);
          return;
        }
        if (blobPromiseRef.current) return;
        wantPlayRef.current = false;
        setPlaying(false);
        releaseAudio(idRef.current);
      });
  };

  const triggerPlaybackFallback = (audio) => {
    if (playbackFallbackRef.current) return;
    playbackFallbackRef.current = true;
    resolveBlobUrl().then((blobUrl) => {
      if (!mountedRef.current || audioRef.current !== audio) return;
      if (!blobUrl) {
        wantPlayRef.current = false;
        setFailedUrl(url);
        setPlaying(false);
        releaseAudio(idRef.current);
        return;
      }
      audio.src = blobUrl;
      if (wantPlayRef.current) {
        startPlayback(audio, triggerPlaybackFallback);
      }
    });
  };

  const toggle = (event) => {
    event.stopPropagation();
    if (!url) return;
    if (playing) {
      stop();
      releaseAudio(idRef.current);
      return;
    }

    let createdFresh = false;
    if (!audioRef.current) {
      createdFresh = true;
      const audio = new Audio();
      audio.preload = "auto";
      playbackFallbackRef.current = Boolean(blobUrlRef.current);

      const onTimeUpdate = () => {
        if (audio.duration) setProgress(audio.currentTime / audio.duration);
      };
      const onLoadedMetadata = () => {
        if (Number.isFinite(audio.duration) && audio.duration >= 0) {
          setProbed({ url, ms: audio.duration * 1000 });
        }
      };
      const onEnded = () => {
        wantPlayRef.current = false;
        setPlaying(false);
        setProgress(0);
        releaseAudio(idRef.current);
      };
      const onError = () => {
        if (!playbackFallbackRef.current && isHttpUrl(url)) {
          triggerPlaybackFallback(audio);
          return;
        }
        if (blobPromiseRef.current) return;
        wantPlayRef.current = false;
        setFailedUrl(url);
        setPlaying(false);
        releaseAudio(idRef.current);
      };

      audio.addEventListener("timeupdate", onTimeUpdate);
      audio.addEventListener("loadedmetadata", onLoadedMetadata);
      audio.addEventListener("ended", onEnded);
      audio.addEventListener("error", onError);
      audioCleanupRef.current = () => {
        audio.removeEventListener("timeupdate", onTimeUpdate);
        audio.removeEventListener("loadedmetadata", onLoadedMetadata);
        audio.removeEventListener("ended", onEnded);
        audio.removeEventListener("error", onError);
        audio.pause();
        detachAudio(audio);
      };
      audioRef.current = audio;

      if (!blobPromiseRef.current) {
        audio.src = blobUrlRef.current ?? url;
      }
    }

    wantPlayRef.current = true;
    claimAudio(idRef.current, stop);

    if (createdFresh && blobPromiseRef.current && !blobUrlRef.current) {
      triggerPlaybackFallback(audioRef.current);
      return;
    }

    startPlayback(audioRef.current, triggerPlaybackFallback);
  };

  const label = failed
    ? "This recording could not be played"
    : playing
      ? "Pause"
      : `Play ${mediaRef?.name ?? "audio"} (click; never on hover)`;
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={0.75}
      data-audio-cell={playing ? "playing" : "paused"}
      sx={{
        minWidth: 0,
        "&:hover .fa-audio-play": { color: "text.primary" },
      }}
    >
      <CustomTooltip show size="small" title={label}>
        <IconButton
          size="small"
          className="fa-audio-play"
          aria-label={playing ? "Pause audio" : "Play audio"}
          onClick={toggle}
          disabled={failed || !url}
          sx={{
            p: 0.25,
            flexShrink: 0,
            color: playing ? "text.primary" : "text.secondary",
          }}
        >
          <Iconify
            icon={
              failed
                ? "solar:danger-triangle-linear"
                : playing
                  ? "solar:pause-linear"
                  : "solar:play-linear"
            }
            width={13}
          />
        </IconButton>
      </CustomTooltip>
      {dense ? (
        <Iconify
          icon="solar:soundwave-linear"
          width={13}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
      ) : !hasPeaks ? (
        <Box
          onClick={toggle}
          data-audio-wave="track"
          sx={{
            cursor: "pointer",
            flexShrink: 0,
            width,
            py: 1,
            display: "flex",
            alignItems: "center",
          }}
        >
          <Box
            sx={{
              position: "relative",
              width: "100%",
              height: 4,
              borderRadius: 2,
              overflow: "hidden",
              bgcolor: "divider",
            }}
          >
            <Box
              data-audio-progress=""
              sx={{
                position: "absolute",
                inset: 0,
                width: `${Math.round(progress * 100)}%`,
                bgcolor: "primary.main",
                transition: "width 0.25s linear",
              }}
            />
          </Box>
        </Box>
      ) : (
        <Box onClick={toggle} sx={{ cursor: "pointer", flexShrink: 0 }}>
          <MiniWaveform
            peaks={mediaRef?.peaks}
            width={width}
            height={20}
            progress={progress}
          />
        </Box>
      )}
      <Typography
        typography="s3"
        color="text.secondary"
        sx={{ ...NUM_SX, flexShrink: 0 }}
      >
        {durationMs != null ? clockOf(durationMs) : "—"}
      </Typography>
    </Stack>
  );
}

AudioCellPlayer.propTypes = {
  mediaRef: PropTypes.object.isRequired,
  width: PropTypes.number,
  dense: PropTypes.bool,
};
