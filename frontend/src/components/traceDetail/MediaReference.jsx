import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import { useObserveMediaUrl } from "src/api/project/observe-media";
import Markdown from "src/utils/safe-markdown";
import {
  containsMediaRef,
  parseMediaRef,
  splitMediaRefSegments,
} from "./mediaRefUtils";

export { parseMediaRef };

const frameSx = {
  display: "block",
  maxWidth: "100%",
  border: "1px solid",
  borderColor: "divider",
  borderRadius: "4px",
};

/** An offloaded image, audio clip, or video, resolved to a short-lived signed URL. */
export default function MediaReference({ token }) {
  const ref = parseMediaRef(token);
  const { data, isError, isLoading } = useObserveMediaUrl(ref?.id);
  // An audio or video element keeps the URL it started with: every read gives
  // a new signed URL, and a new src would restart playback. It takes the
  // newest URL only when the element fails (the old one expired).
  // The pin belongs to one media id: a reference that changes its token
  // (the same component shown for another span) starts from its own URL.
  const [pinned, setPinned] = useState({ id: null, url: null });
  const [failedImageUrl, setFailedImageUrl] = useState(null);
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
  if (failedImageUrl === data.url) {
    return (
      <Typography variant="caption" color="text.secondary">
        Media unavailable
      </Typography>
    );
  }
  return (
    <Box
      component="img"
      src={data.url}
      alt="Image in this message"
      loading="lazy"
      referrerPolicy="no-referrer"
      onError={() => setFailedImageUrl(data.url)}
      sx={{
        ...frameSx,
        alignSelf: "flex-start",
        maxHeight: 240,
        objectFit: "contain",
      }}
    />
  );
}

MediaReference.propTypes = { token: PropTypes.string.isRequired };

/**
 * Markdown renderer that resolves offloaded `@@@fi-media:...@@@` references
 * inline while keeping fenced code blocks intact. When no token is present,
 * renders plain `<Markdown>` with zero extra wrapper nodes.
 */
export function MediaAwareMarkdown({ children, ...markdownProps }) {
  if (typeof children !== "string" || !containsMediaRef(children)) {
    return <Markdown {...markdownProps}>{children}</Markdown>;
  }
  const segments = splitMediaRefSegments(children);
  if (segments.length === 1 && segments[0].type === "media") {
    return <MediaReference token={segments[0].token} />;
  }
  return (
    <Stack spacing={1}>
      {segments.map((segment, index) => {
        if (segment.type === "media") {
          return (
            <MediaReference
              key={`${index}-${segment.token}`}
              token={segment.token}
            />
          );
        }
        if (segment.type === "fenced") {
          return (
            <Stack key={`fenced-${index}`} spacing={0.75}>
              <Markdown {...markdownProps}>{segment.text}</Markdown>
              {segment.tokens.map((token) => (
                <MediaReference key={token} token={token} />
              ))}
            </Stack>
          );
        }
        return (
          <Markdown key={`text-${index}`} {...markdownProps}>
            {segment.text}
          </Markdown>
        );
      })}
    </Stack>
  );
}

MediaAwareMarkdown.propTypes = {
  children: PropTypes.string,
};
