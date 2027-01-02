import React, { useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack, Typography } from "@mui/material";
import { useObserveMediaUrl } from "src/api/project/observe-media";
import { replayBlockPropsForUrl } from "src/utils/replay-block";
import Markdown from "src/utils/safe-markdown";
import {
  DEFAULT_MEDIA_LIMIT,
  containsMediaRef,
  extractMediaRefs,
  formatMediaRefsForSummary,
  parseMediaRef,
  splitMediaRefSegments,
  tryParseJsonContainer,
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
  const isTimedMedia = Boolean(
    ref &&
      (ref.mimeType.startsWith("audio/") || ref.mimeType.startsWith("video/")),
  );
  const effectiveUrl = isTimedMedia ? mediaSrc : data?.url;

  if (!ref || (!effectiveUrl && (isError || !isLoading))) {
    return (
      <Typography
        data-search-skip="true"
        variant="caption"
        color="text.secondary"
      >
        Media unavailable
      </Typography>
    );
  }
  if (isLoading && !effectiveUrl) {
    return (
      <Typography
        data-search-skip="true"
        variant="caption"
        color="text.secondary"
      >
        Loading media…
      </Typography>
    );
  }
  if (ref.mimeType.startsWith("audio/")) {
    return (
      <audio
        controls
        src={effectiveUrl}
        {...replayBlockPropsForUrl(effectiveUrl)}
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
        src={effectiveUrl}
        {...replayBlockPropsForUrl(effectiveUrl)}
        onError={takeNewest}
        aria-label="Video in this message"
        sx={{ ...frameSx, maxHeight: 320, width: "100%" }}
      />
    );
  }
  if (failedImageUrl === effectiveUrl) {
    return (
      <Typography
        data-search-skip="true"
        variant="caption"
        color="text.secondary"
      >
        Media unavailable
      </Typography>
    );
  }
  return (
    <Box
      component="img"
      src={effectiveUrl}
      {...replayBlockPropsForUrl(effectiveUrl)}
      alt="Image in this message"
      loading="lazy"
      referrerPolicy="no-referrer"
      onError={() => setFailedImageUrl(effectiveUrl)}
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

/** Bounded list of resolved media items so large payloads do not flood URL fetches. */
export function MediaReferenceList({ tokens, limit = DEFAULT_MEDIA_LIMIT }) {
  const [visibleCount, setVisibleCount] = useState(limit);
  if (!Array.isArray(tokens) || tokens.length === 0) return null;
  const shown = tokens.slice(0, visibleCount);
  const remaining = tokens.length - shown.length;
  return (
    <Stack spacing={1}>
      {shown.map((token, index) => (
        <MediaReference key={`${index}-${token}`} token={token} />
      ))}
      {remaining > 0 && (
        <Button
          size="small"
          variant="text"
          data-search-skip="true"
          onClick={() => setVisibleCount((count) => count + limit)}
          sx={{ alignSelf: "flex-start", px: 0, minWidth: 0 }}
        >
          {`Show ${remaining} more media ${remaining === 1 ? "item" : "items"}`}
        </Button>
      )}
    </Stack>
  );
}

MediaReferenceList.propTypes = {
  tokens: PropTypes.arrayOf(PropTypes.string).isRequired,
  limit: PropTypes.number,
};

/**
 * Markdown renderer that resolves offloaded `@@@fi-media:...@@@` references
 * inline while keeping fenced code blocks and JSON containers intact. When no
 * token is present, renders plain `<Markdown>` with zero extra wrapper nodes.
 */
export function MediaAwareMarkdown({
  children,
  limit = DEFAULT_MEDIA_LIMIT,
  hideShowMore = false,
  ...markdownProps
}) {
  const [visibleLimit, setVisibleLimit] = useState(limit);
  const effectiveLimit = hideShowMore ? limit : visibleLimit;

  const parsedView = useMemo(() => {
    if (typeof children !== "string" || !containsMediaRef(children)) {
      return null;
    }
    const jsonInfo = tryParseJsonContainer(children);
    if (jsonInfo) {
      return {
        kind: "json",
        tokens: extractMediaRefs(children),
        formatted: formatMediaRefsForSummary(jsonInfo.formatted),
      };
    }
    return {
      kind: "segments",
      segments: splitMediaRefSegments(children),
    };
  }, [children]);

  if (!parsedView) {
    return <Markdown {...markdownProps}>{children}</Markdown>;
  }

  if (parsedView.kind === "json") {
    const { tokens, formatted } = parsedView;
    return (
      <Stack spacing={1}>
        {hideShowMore ? (
          tokens
            .slice(0, effectiveLimit)
            .map((token, idx) => (
              <MediaReference key={`${idx}-${token}`} token={token} />
            ))
        ) : (
          <MediaReferenceList tokens={tokens} limit={limit} />
        )}
        <Box
          component="pre"
          sx={{
            m: 0,
            p: 1,
            bgcolor: "background.neutral",
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "4px",
            overflow: "auto",
            fontSize: 11,
            fontFamily: "monospace",
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
          }}
        >
          <code>{formatted}</code>
        </Box>
      </Stack>
    );
  }

  const { segments } = parsedView;
  if (segments.length === 1 && segments[0].type === "media") {
    return effectiveLimit > 0 ? (
      <MediaReference token={segments[0].token} />
    ) : null;
  }

  let renderedMedia = 0;
  let hiddenMedia = 0;
  const takeTokens = (tokens) => {
    const allowed = [];
    for (const token of tokens) {
      if (renderedMedia < effectiveLimit) {
        renderedMedia += 1;
        allowed.push(token);
      } else {
        hiddenMedia += 1;
      }
    }
    return allowed;
  };

  const nodes = [];
  segments.forEach((segment, index) => {
    if (segment.type === "media") {
      if (renderedMedia < effectiveLimit) {
        renderedMedia += 1;
        nodes.push(
          <MediaReference
            key={`${index}-${segment.token}`}
            token={segment.token}
          />,
        );
      } else {
        hiddenMedia += 1;
      }
      return;
    }
    if (segment.type === "fenced") {
      const allowed = takeTokens(segment.tokens);
      nodes.push(
        <Stack key={`fenced-${index}`} spacing={0.75}>
          <Markdown {...markdownProps}>{segment.text}</Markdown>
          {allowed.map((token, tokenIdx) => (
            <MediaReference key={`${tokenIdx}-${token}`} token={token} />
          ))}
        </Stack>,
      );
      return;
    }
    const inlineTokens = segment.tokens ? takeTokens(segment.tokens) : [];
    if (inlineTokens.length > 0) {
      nodes.push(
        <Stack key={`text-${index}`} spacing={0.75}>
          <Markdown {...markdownProps}>{segment.text}</Markdown>
          {inlineTokens.map((token, tokenIdx) => (
            <MediaReference key={`${tokenIdx}-${token}`} token={token} />
          ))}
        </Stack>,
      );
      return;
    }
    nodes.push(
      <Markdown key={`text-${index}`} {...markdownProps}>
        {segment.text}
      </Markdown>,
    );
  });

  return (
    <Stack spacing={1}>
      {nodes}
      {!hideShowMore && hiddenMedia > 0 && (
        <Button
          size="small"
          variant="text"
          data-search-skip="true"
          onClick={() => setVisibleLimit((count) => count + limit)}
          sx={{ alignSelf: "flex-start", px: 0, minWidth: 0 }}
        >
          {`Show ${hiddenMedia} more media ${hiddenMedia === 1 ? "item" : "items"}`}
        </Button>
      )}
    </Stack>
  );
}

MediaAwareMarkdown.propTypes = {
  children: PropTypes.string,
  limit: PropTypes.number,
  hideShowMore: PropTypes.bool,
};
