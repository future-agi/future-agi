import PropTypes from "prop-types";
import { useState } from "react";
import { Box, Button, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";

export function isPlainRecord(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function hasUnsafeUrlChars(value) {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code <= 0x1f || code === 0x7f || code === 0x5c) return true;
  }
  return false;
}

export function isSafeMediaUrl(url, mediaKind) {
  if (typeof url !== "string") return false;
  const trimmed = url.trim();
  if (!trimmed || hasUnsafeUrlChars(trimmed)) return false;
  if (trimmed.startsWith("/")) {
    return (
      trimmed.length > 1 &&
      trimmed.charCodeAt(1) > 0x20 &&
      trimmed[1] !== "/" &&
      trimmed[1] !== "\\"
    );
  }
  if (trimmed.startsWith("https://") || trimmed.startsWith("http://")) {
    return true;
  }
  const normalizedKind =
    typeof mediaKind === "string" ? mediaKind.trim().toLowerCase() : "";
  if (normalizedKind === "audio") {
    return (
      trimmed.startsWith("data:audio/wav;base64,") ||
      trimmed.startsWith("data:audio/mpeg;base64,")
    );
  }
  return (
    trimmed.startsWith("data:image/png;base64,") ||
    trimmed.startsWith("data:image/jpeg;base64,") ||
    trimmed.startsWith("data:image/webp;base64,")
  );
}

/**
 * Reusable image / audio media preview for a synthetic corpus episode.
 * Used both in the full CorpusEpisodePanel (Replay & Actions) and inline
 * above the Transcript tab (`compact`).
 */
export default function CorpusEpisodeMedia({ corpusEpisode, compact = false }) {
  const [zoomed, setZoomed] = useState(false);

  if (!isPlainRecord(corpusEpisode)) {
    return null;
  }

  const mediaKind =
    typeof corpusEpisode.media_kind === "string"
      ? corpusEpisode.media_kind.trim().toLowerCase()
      : null;
  const mediaUrl = isSafeMediaUrl(corpusEpisode.media_url, mediaKind)
    ? corpusEpisode.media_url.trim()
    : null;
  if (!mediaUrl) {
    return null;
  }

  const caption =
    typeof corpusEpisode.caption === "string" && corpusEpisode.caption.trim()
      ? corpusEpisode.caption.trim()
      : null;

  if (mediaKind === "audio") {
    return (
      <Box
        data-testid="corpus-audio-container"
        sx={{
          p: compact ? 1 : 1.25,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
          bgcolor: "background.neutral",
        }}
      >
        <Stack spacing={0.75}>
          <Stack direction="row" spacing={0.75} alignItems="center">
            <Iconify icon="solar:volume-loud-linear" width={16} />
            <Typography variant="caption" color="text.secondary" fontWeight={600}>
              Audio input
            </Typography>
          </Stack>
          <Box
            component="audio"
            controls
            src={mediaUrl}
            data-testid="corpus-episode-audio"
            sx={{ width: "100%" }}
          />
          {caption && (
            <Typography variant="caption" color="text.secondary">
              {caption}
            </Typography>
          )}
        </Stack>
      </Box>
    );
  }

  return (
    <Box
      data-testid="corpus-image-container"
      sx={{
        p: 1,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.paper",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        sx={{ mb: 0.75 }}
      >
        <Typography variant="caption" color="text.secondary" fontWeight={600}>
          {caption || "Document input"}
        </Typography>
        <Button
          size="small"
          variant="outlined"
          onClick={() => setZoomed((prev) => !prev)}
          startIcon={
            <Iconify
              icon={
                zoomed
                  ? "solar:magnifier-zoom-out-linear"
                  : "solar:magnifier-zoom-in-linear"
              }
              width={14}
            />
          }
        >
          {zoomed ? "Reset zoom" : "Zoom in"}
        </Button>
      </Stack>
      <Box
        sx={{
          maxHeight: zoomed ? 720 : compact ? 220 : 320,
          overflow: "auto",
          borderRadius: 0.5,
          bgcolor: "background.neutral",
        }}
      >
        <Box
          component="img"
          src={mediaUrl}
          alt={caption || "Corpus episode document"}
          data-testid="corpus-episode-image"
          sx={{
            display: "block",
            width: zoomed ? "160%" : "100%",
            maxWidth: zoomed ? "none" : "100%",
            height: "auto",
            objectFit: "contain",
          }}
        />
      </Box>
    </Box>
  );
}

CorpusEpisodeMedia.propTypes = {
  corpusEpisode: PropTypes.shape({
    media_kind: PropTypes.string,
    media_url: PropTypes.string,
    caption: PropTypes.string,
  }),
  compact: PropTypes.bool,
};
