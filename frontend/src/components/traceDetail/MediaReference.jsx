import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import { useObserveMediaUrl } from "src/api/project/observe-media";

const REF_PATTERN =
  /^@@@fi-media:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}):([A-Za-z0-9.+-]+\/[A-Za-z0-9.+-]+):(\d+)@@@$/;

/** `{id, mimeType, sizeBytes}` of an offloaded-media token, else null. */
export function parseMediaRef(value) {
  const match =
    typeof value === "string" ? REF_PATTERN.exec(value.trim()) : null;
  return match
    ? { id: match[1], mimeType: match[2], sizeBytes: Number(match[3]) }
    : null;
}

const frameSx = {
  display: "block",
  maxWidth: "100%",
  border: "1px solid",
  borderColor: "divider",
  borderRadius: "4px",
};

/** An offloaded image or audio clip, resolved to a short-lived signed URL. */
export default function MediaReference({ token }) {
  const ref = parseMediaRef(token);
  const { data, isError, isLoading } = useObserveMediaUrl(ref?.id);
  // An audio or video element keeps the URL it started with: every read gives
  // a new signed URL, and a new src would restart playback. It takes the
  // newest URL only when the element fails (the old one expired).
  // The pin belongs to one media id: a reference that changes its token
  // (the same component shown for another span) starts from its own URL.
  const [pinned, setPinned] = useState({ id: null, url: null });
  useEffect(() => {
    if (ref?.id && data?.url)
      setPinned((current) =>
        current.id === ref.id ? current : { id: ref.id, url: data.url },
      );
  }, [ref?.id, data?.url]);
  const takeNewest = () =>
    ref?.id && data?.url && setPinned({ id: ref.id, url: data.url });
  const mediaSrc = pinned.id === ref?.id && pinned.url ? pinned.url : data?.url;

  if (!ref || isError || (!isLoading && !data?.url)) {
    return (
      <Typography variant="caption" color="text.secondary">
        Media unavailable
      </Typography>
    );
  }
  if (isLoading) {
    return (
      <Typography variant="caption" color="text.secondary">
        Loading media…
      </Typography>
    );
  }
  if (ref.mimeType.startsWith("audio/")) {
    return (
      <audio
        controls
        src={mediaSrc}
        onError={takeNewest}
        aria-label="Audio in this message"
        style={{ width: "100%" }}
      />
    );
  }
  if (ref.mimeType.startsWith("video/")) {
    return (
      <Box
        component="video"
        controls
        src={mediaSrc}
        onError={takeNewest}
        aria-label="Video in this message"
        sx={{ ...frameSx, maxHeight: 320, width: "100%" }}
      />
    );
  }
  return (
    <Box
      component="img"
      src={data.url}
      alt="Image in this message"
      loading="lazy"
      sx={{ ...frameSx, maxHeight: 240, objectFit: "contain" }}
    />
  );
}

MediaReference.propTypes = { token: PropTypes.string.isRequired };
