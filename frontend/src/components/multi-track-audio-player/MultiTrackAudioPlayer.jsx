/* eslint-disable no-restricted-syntax -- ds: data colours (waveform colours) */
import React, {
  useEffect,
  useMemo,
  useRef,
  useCallback,
  useState,
  memo,
} from "react";
import MultiTrack from "wavesurfer-multitrack";
import PropTypes from "prop-types";
import { alpha, useTheme } from "@mui/material/styles";
import { Box, IconButton, Stack, Typography } from "@mui/material";
import { darkenColor } from "src/utils/utils";
import AudioDownloadButton from "src/sections/test-detail/AudioDownloadButton";
import RecordingFailure from "./RecordingFailure";
import { UNAVAILABLE, LOAD_FAILED } from "./failureVariants";
import { ShowComponent } from "../show";
import Iconify from "../iconify";

export const MemoizedBarsIcon = memo(() => (
  <Iconify icon="svg-spinners:bars-scale" width={18} height={18} />
));

MemoizedBarsIcon.displayName = "MemoizedBarsIcon";

// MediaError codes worth telling apart; the rest mean the source itself
// could not be used. https://developer.mozilla.org/docs/Web/API/MediaError
const MEDIA_ERR_NETWORK = 2;
const MEDIA_ERR_DECODE = 3;

// The multitrack stops a track itself a frame before its end, so "at the end"
// has to allow for that gap.
const END_TOLERANCE_S = 0.25;

const ignoreAbortError = (err) => {
  if (err?.name !== "AbortError") throw err;
};

const safePlay = (player) =>
  Promise.resolve(player?.play?.()).catch(ignoreAbortError);

const MultiTrackAudioPlayer = ({
  trackUrls,
  audioUrls,
  id,
  height = 50,
  allowDownload = true,
  onInstance,
}) => {
  const theme = useTheme();
  const isDarkMode = theme.palette.mode === "dark";
  const cursorColor = theme.palette.text.primary;
  const trackBackground = theme.palette.background.paper;
  const fallbackWaveColor = theme.palette.text.secondary;
  const multiTrackAudioRef = useRef(null);
  const mtRef = useRef(null);
  const mediasRef = useRef([]);
  const onInstanceRef = useRef(onInstance);
  // The instance handed to onInstance, with the dispose function it returned,
  // so tearing that instance down can let the subscriber release it first.
  const reportedRef = useRef(null);
  // Set once every track of a load is ready: { load, multitrack }.
  const [loaded, setLoaded] = useState(null);
  const [failure, setFailure] = useState(null);
  const [attempt, setAttempt] = useState(0);
  // trackUrls is always the fixed [customer, assistant] pair; either side can
  // arrive with no recording. Everything below is driven off the tracks that
  // actually have one to play.
  const playable = useMemo(
    () => trackUrls.filter(({ url }) => url),
    [trackUrls],
  );
  // Everything the tracks are built from. A new object means a new load, and
  // readiness only counts for the load that recorded it, so a rebuild shows
  // the loader in the same render that asks for it.
  const load = useMemo(
    () => ({
      playable,
      height,
      cursorColor,
      trackBackground,
      isDarkMode,
      fallbackWaveColor,
      attempt,
    }),
    [
      playable,
      height,
      cursorColor,
      trackBackground,
      isDarkMode,
      fallbackWaveColor,
      attempt,
    ],
  );
  const isReady = loaded?.load === load && !failure;

  // Keep latest onInstance in a ref so the instance callback fires with the
  // freshest handler without re-running the WaveSurfer init effect.
  useEffect(() => {
    onInstanceRef.current = onInstance;
  }, [onInstance]);

  const [isPlaying, setIsPlaying] = useState(false);
  useEffect(() => {
    // A track with nothing to play is simply not built. Callers never hand
    // over a set with no URL at all: AudioPlayerCustom says "No recording
    // found" for a call without one, and StereoMultiTrackPlayer reports a
    // failed stereo split itself.
    //
    // A new load starts out neither ready nor playing, whatever the last one
    // was doing, so the first click on the rebuilt tracks plays them.
    setLoaded(null);
    setIsPlaying(false);
    if (!multiTrackAudioRef.current || playable.length === 0) return;
    let cancelled = false;
    setFailure(null);

    // The player owns one media element per track and hands it to the track
    // below. wavesurfer-multitrack emits no error event, and when a track's
    // media never loads it leaves `wavesurfers` empty forever, so an element
    // we own is the only thing that can report that failure.
    // "metadata" is enough to surface a refused source without pulling the
    // whole file up front; wavesurfer fetches it separately for the waveform
    // regardless.
    const medias = playable.map(() => {
      const media = new Audio();
      media.preload = "metadata";
      if (typeof media.play === "function") {
        const nativePlay = media.play.bind(media);
        media.play = () => Promise.resolve(nativePlay()).catch(ignoreAbortError);
      }
      return media;
    });
    mediasRef.current = medias;

    const onMediaError = (media) => () => {
      const code = media.error?.code;
      // A source the server refused (403/404/CORS) is a recording we cannot
      // reach at all; a dropped download or a file we cannot decode is worth
      // another attempt. First failure wins, so two tracks failing for
      // different reasons cannot flip the variant on arrival order.
      setFailure(
        (prev) =>
          prev ??
          (code === MEDIA_ERR_NETWORK || code === MEDIA_ERR_DECODE
            ? LOAD_FAILED
            : UNAVAILABLE),
      );
    };
    const mediaErrorHandlers = medias.map((media) => {
      const handler = onMediaError(media);
      media.addEventListener("error", handler);
      return handler;
    });

    // Only the button changes `isPlaying`, so the end of the recording has to
    // be caught here or the button keeps showing pause. Listen for "pause",
    // not "ended": the multitrack pauses each track itself a frame before its
    // end, so "ended" never fires. Tracks can differ in length, so wait until
    // the last one has stopped.
    const onMediaPause = () => {
      if (cancelled) return;
      if (medias.every((media) => media.paused)) setIsPlaying(false);
    };
    medias.forEach((media) => media.addEventListener("pause", onMediaPause));

    const tracks = playable.map(({ url, color, name, peaks }, index) => {
      const darkBaseColor = color || fallbackWaveColor;
      const lightBaseColor = color || "#94A3B8";
      const waveColor = isDarkMode ? alpha(darkBaseColor, 0.42) : lightBaseColor;
      const progressColor = isDarkMode
        ? darkBaseColor
        : lightBaseColor.startsWith("#")
          ? darkenColor(lightBaseColor, 0.5, 0.5)
          : alpha(lightBaseColor, 0.65);
      return {
      id: `track-${index}`,
      url,
      peaks: peaks ? [peaks] : undefined,
      options: {
        waveColor,
        progressColor,
        height: height,
        barWidth: 2,
        barGap: 5,
        barHeight: 0.5,
        barRadius: 2,
        // Supplying `media` opts the track out of the library's iOS
        // WebAudioPlayer branch (multi-track sync, getChannelData() peaks).
        // Accepted because the dashboard is desktop-only, and owning the
        // element is the only way to observe a load error.
        media: medias[index],
      },
      name: `${name}`,
      };
    });

    const multitrack = new MultiTrack(tracks, {
      container: multiTrackAudioRef.current,
      cursorColor,
      cursorWidth: 2,
      trackBackground,

      rightButtonDrag: true,
      dragBounds: true,
    });

    mtRef.current = multitrack;

    // The wavesurfers only exist once the multitrack reports canplay, so the
    // success path has to wait for it. A track whose media never loads never
    // gets this far — that is what the media listeners above are for.
    //
    // Bound to `multitrack`, never `mtRef.current`: destroy() leaves its own
    // listeners attached, so a torn-down instance can still emit canplay and
    // must not subscribe "ready" handlers to whatever instance is current. In
    // wavesurfer-multitrack 0.4.12 destroy() mid-load is a no-op — its async
    // init chain has no cancellation and keeps resolving after teardown — so
    // `cancelled` is checked in every handler this chain can still reach, not
    // just here.
    //
    // Readiness belongs to this load alone. Each track counts once, however
    // many times it reports ready, and the load is complete when every one of
    // its own tracks has.
    const readyTracks = new Set();
    multitrack.on("canplay", () => {
      // Teardown's destroy() came too early to reach the wavesurfers a late
      // load has just built, so this instance is destroyed again now.
      if (cancelled) {
        multitrack.destroy();
        return;
      }
      playable.forEach((_, index) => {
        const currentWave = multitrack.wavesurfers?.[index];
        currentWave?.on("ready", () => {
          if (cancelled || readyTracks.has(index)) return;
          readyTracks.add(index);
          if (readyTracks.size === playable.length) {
            setLoaded({ load, multitrack });
          }
        });
      });
    });

    return () => {
      // Set before destroy(): the chain above outlives it and would otherwise
      // keep landing "ready" against whatever instance is current.
      cancelled = true;
      // Listeners come off before destroy(), which sets src = "" on every
      // element — that resolves against the document URL and would otherwise
      // fire a spurious "source refused" error per track. Do not reorder.
      medias.forEach((media, index) => {
        media.removeEventListener("error", mediaErrorHandlers[index]);
        media.removeEventListener("pause", onMediaPause);
      });
      // Whoever was handed this instance lets go of it while it still works.
      const reported = reportedRef.current;
      if (reported?.multitrack === multitrack) {
        reportedRef.current = null;
        if (typeof reported.dispose === "function") reported.dispose();
      }
      multitrack.destroy();
      // Every element this load owns stops downloading and playing: paused,
      // its source removed, and reloaded with none so the browser drops the
      // request. destroy() does not reach them mid-load. Done after destroy(),
      // which sets src = "" once loaded, so each ends with no source at all.
      medias.forEach((media) => {
        media.pause();
        media.removeAttribute("src");
        media.load();
      });
      mtRef.current = null;
    };
    // `load` changes with every input above and with `attempt`, the retry
    // lever: bumping it tears the tracks down and rebuilds them from scratch.
  }, [
    load,
    playable,
    height,
    cursorColor,
    trackBackground,
    isDarkMode,
    fallbackWaveColor,
  ]);

  useEffect(() => {
    if (!isReady) return;
    const { multitrack } = loaded;
    // Only the instance this load built, while it is still the live one, and
    // only once. The build effect above runs first in a commit, so a rebuild
    // has already replaced `mtRef.current` by the time this reads it.
    if (
      multitrack !== mtRef.current ||
      reportedRef.current?.multitrack === multitrack
    ) {
      return;
    }

    // Hand the instance up to parents once every track is loaded. This runs
    // after render so parents can subscribe/seek without triggering React's
    // "setState while rendering another component" warning. What the parent
    // returns is called when this instance is torn down.
    const dispose = onInstanceRef.current?.({
      multitrack,
      wavesurfers: loaded.load.playable.map(
        (__, index) => multitrack.wavesurfers?.[index],
      ),
    });
    reportedRef.current = { multitrack, dispose };
  }, [isReady, loaded]);

  const togglePlay = useCallback(() => {
    if (!mtRef.current || !isReady) return;
    if (isPlaying) {
      mtRef.current.pause();
      setIsPlaying(false);
    } else {
      // Playing from the end would only replay the last frame and stop, so a
      // finished recording starts over.
      const end = Math.max(
        0,
        ...mediasRef.current.map((media) => media.duration || 0),
      );
      if (end && mtRef.current.getCurrentTime() >= end - END_TOLERANCE_S) {
        mtRef.current.setTime(0);
      }
      safePlay(mtRef.current);
      setIsPlaying(true);
    }
  }, [isPlaying, isReady]);

  return (
    <Stack
      direction="column"
      gap={0}
      sx={{
        width: "100%",
        borderRadius: "4px",
      }}
    >
      <Box
        sx={{
          position: "relative",
          // A failure occupies exactly the footprint the waveform would have
          // had, so nothing below it shifts. The drawer that hosts this is what
          // decides where that block sits vertically.
          ...(failure
            ? { height: height * playable.length + 20 }
            : { minHeight: !isReady ? height * playable.length + 20 : "auto" }),
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        {failure && (
          <RecordingFailure
            variant={failure}
            onRetry={() => setAttempt((n) => n + 1)}
          />
        )}
        {!isReady && !failure && (
          <Box
            sx={{
              position: "absolute",
              top: 0,
              left: 0,
              right: 0,
              bottom: 0,
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              bgcolor: "background.paper",
              zIndex: 10,
              gap: 1.5,
            }}
          >
            <MemoizedBarsIcon />
            <Typography typography="s1" fontWeight="fontWeightMedium">
              Painting sound waves...
            </Typography>
          </Box>
        )}
        <Box
          ref={multiTrackAudioRef}
          sx={{
            visibility: !isReady ? "hidden" : "visible",
            opacity: !isReady ? 0 : 1,
            transition: "opacity 0.2s ease-in-out",
            // The hidden container reserves 170px, which would prop the
            // failure box open past the footprint above.
            minHeight: failure ? 0 : 170,
            height: failure ? 0 : undefined,
          }}
        />
      </Box>

      {/* Nothing to play and nothing to download once a track has failed, so
          the whole transport goes rather than leaving a dead play button
          beside the failure message. */}
      {!failure && (
        <Stack
          direction="row"
          justifyContent="space-between"
          alignItems="center"
          sx={{
            width: "100%",
            paddingTop: 1.4,
          }}
        >
          <IconButton
            aria-label="play-pause"
            onClick={(event) => {
              event.stopPropagation();
              togglePlay();
            }}
            disabled={!isReady}
            sx={{
              padding: "6px",
              bgcolor: "background.paper",
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "4px",
              opacity: isReady ? 1 : 0.5,
            }}
          >
            <Iconify
              icon={isPlaying ? "solar:pause-linear" : "solar:play-linear"}
              width={18}
              sx={{
                ...(isDarkMode ? { color: "text.primary" } : {}),
                pointerEvents: "none",
              }}
            />
          </IconButton>
          <ShowComponent condition={allowDownload && isReady}>
            <AudioDownloadButton
              audioUrls={{
                mono:
                  audioUrls?.mono?.combinedUrl ||
                  audioUrls?.combined ||
                  (typeof audioUrls?.mono === "string" ? audioUrls.mono : ""),
                stereo: audioUrls?.stereoUrl || audioUrls?.stereo,
                assistant:
                  audioUrls?.mono?.assistantUrl || audioUrls?.assistant,
                customer: audioUrls?.mono?.customerUrl || audioUrls?.customer,
              }}
              filename={`recording-${id || "audio"}.wav`}
              size="small"
              sx={{
                padding: "6px",
                bgcolor: "background.paper",
                border: "1px solid",
                borderColor: "divider",
                borderRadius: 0.5,
                opacity: isReady ? 1 : 0.5,
              }}
            />
          </ShowComponent>
        </Stack>
      )}
    </Stack>
  );
};

export default MultiTrackAudioPlayer;

MultiTrackAudioPlayer.propTypes = {
  trackUrls: PropTypes.arrayOf(PropTypes.object),
  audioUrls: PropTypes.object,
  id: PropTypes.string,
  height: PropTypes.number,
  allowDownload: PropTypes.bool,
  onInstance: PropTypes.func,
};
