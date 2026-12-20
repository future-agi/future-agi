import { useCallback, useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import useAttachmentGrants from "./useAttachmentGrants";
import { MediaPlaceholder } from "./AttachmentImage";
import { unavailableLabels } from "./attachmentPlacement";

// Container types the browser element is given. Anything else stays a
// placeholder.
const PLAYABLE = {
  audio: new Set([
    "audio/wav",
    "audio/ogg",
    "audio/mpeg",
    "audio/mp4",
    "audio/webm",
    "audio/flac",
  ]),
  video: new Set(["video/mp4", "video/webm"]),
};

/**
 * Native audio or video for one occurrence.
 *
 * Nothing is resolved or fetched until the viewer asks. After that the
 * element streams Range requests from the same-origin gateway
 * (preload="metadata", never a whole-file download). When the grant is
 * renewed the source is swapped in place, keeping position and play state.
 * When an auth context change (token refresh, logout, organization switch)
 * withdraws the grant, the source is dropped at once and the replacement
 * picks up where the viewer was. A media error (for example an evicted
 * session cookie) gets ONE automatic reauthorization on a new media session,
 * resuming in place; a second error waits for the viewer to press Retry.
 */
export default function AttachmentMedia({ projectId, request, item, label }) {
  const { modality, mime_type: mimeType } = item.reference;
  const [requested, setRequested] = useState(false);
  const [failed, setFailed] = useState(false);
  const elementRef = useRef(null);
  // Position and play state saved when a source is dropped, for its successor.
  const withdrawn = useRef(null);
  // Whether the one automatic recovery has been spent.
  const recovered = useRef(false);
  const { status, results, retry } = useAttachmentGrants(projectId, [request], {
    enabled: requested,
    renew: true,
  });
  const result = results[0];
  const path =
    status === "ready" && result?.status === "ready"
      ? result.gateway_path
      : null;

  useEffect(() => {
    const element = elementRef.current;
    if (!element) return undefined;
    if (!path) {
      // Stop streaming on a grant the hook no longer holds.
      if (element.getAttribute("src")) {
        withdrawn.current = {
          position: element.currentTime || 0,
          resume: !element.paused,
        };
        element.pause();
        element.removeAttribute("src");
        element.load();
      }
      return undefined;
    }
    const kept = withdrawn.current;
    withdrawn.current = null;
    const position = kept ? kept.position : element.currentTime || 0;
    const resume = kept ? kept.resume : element.src && !element.paused;
    const restore = () => {
      if (position) element.currentTime = position;
      if (resume) void element.play()?.catch?.(() => {});
    };
    element.addEventListener("loadedmetadata", restore, { once: true });
    element.src = path;
    element.load();
    return () => element.removeEventListener("loadedmetadata", restore);
  }, [path]);

  // A media element that React detaches keeps playing and buffering, so stop
  // it and drop its grant-bearing source whenever it is replaced or removed.
  const attach = useCallback((node) => {
    const previous = elementRef.current;
    if (previous && previous !== node) {
      previous.pause();
      previous.removeAttribute("src");
      previous.load();
    }
    elementRef.current = node;
  }, []);

  const noun = modality === "video" ? "video" : "audio";
  if (item.status !== "ready")
    return <MediaPlaceholder status={item.status} height={64} />;
  if (!PLAYABLE[modality]?.has(mimeType))
    return <MediaPlaceholder status="unavailable" height={64} />;
  if (!requested)
    return (
      <Button
        size="small"
        color="inherit"
        variant="outlined"
        startIcon={<Iconify icon="solar:play-linear" width={14} />}
        onClick={() => setRequested(true)}
        aria-label={`Load ${noun}: ${label}`}
        sx={{ alignSelf: "flex-start" }}
      >
        {modality === "video" ? "Load video" : "Load audio"}
      </Button>
    );
  const unavailable =
    failed ||
    status === "unavailable" ||
    (status === "ready" && result?.status !== "ready");
  return (
    <Stack spacing={0.5}>
      {unavailable ? (
        <MediaPlaceholder
          status={failed ? "unavailable" : result?.status || "unavailable"}
          height={64}
        >
          <Button
            size="small"
            color="inherit"
            onClick={() => {
              recovered.current = false;
              setFailed(false);
              retry();
            }}
          >
            Retry
          </Button>
        </MediaPlaceholder>
      ) : (
        <Box
          component={modality === "video" ? "video" : "audio"}
          ref={attach}
          controls
          preload="metadata"
          aria-label={label}
          onError={() => {
            const element = elementRef.current;
            if (recovered.current || !element?.getAttribute("src")) {
              setFailed(true);
              return;
            }
            // Do not retry the refused grant itself: drop it but keep the
            // viewer's place for the fresh one.
            recovered.current = true;
            withdrawn.current = {
              position: element.currentTime || 0,
              resume: !element.paused,
            };
            element.removeAttribute("src");
            element.load();
            retry();
          }}
          sx={{
            width: "100%",
            maxHeight: modality === "video" ? 320 : undefined,
            borderRadius: "4px",
            bgcolor: modality === "video" ? "common.black" : undefined,
          }}
        />
      )}
      {status === "loading" && (
        <Typography variant="caption" color="text.secondary" role="status">
          {`Preparing ${noun}…`}
        </Typography>
      )}
    </Stack>
  );
}
AttachmentMedia.propTypes = {
  projectId: PropTypes.string.isRequired,
  request: PropTypes.object.isRequired,
  item: PropTypes.object.isRequired,
  label: PropTypes.string.isRequired,
};

// Download extension per type; the attachment's own file name is never used.
const fileNames = {
  "application/pdf": "pdf",
  "application/octet-stream": "bin",
};

/**
 * A chip for a file or PDF. Nothing renders inline: there is no sandboxed
 * PDF derivative yet, and the original never goes into an iframe, object or
 * embed. Download resolves a fresh grant only when clicked and saves through
 * a same-origin `download` link, so the browser never navigates to the bytes.
 */
export function AttachmentFile({ projectId, request, item, label }) {
  const [requested, setRequested] = useState(false);
  const { status, results, retry } = useAttachmentGrants(projectId, [request], {
    enabled: requested,
  });
  const result = results[0];
  const isPdf = item.reference.mime_type === "application/pdf";

  useEffect(() => {
    if (!requested || status === "loading" || status === "idle") return;
    if (status === "ready" && result?.status === "ready") {
      const link = document.createElement("a");
      link.href = result.gateway_path;
      link.download = `attachment-${item.reference.occurrence_id.slice(0, 8)}.${fileNames[item.reference.mime_type] || "bin"}`;
      link.rel = "noopener noreferrer";
      link.referrerPolicy = "no-referrer";
      link.style.display = "none";
      document.body.appendChild(link);
      link.click();
      link.remove();
    }
    // A finished download lets the grant go; a denial stays on screen.
    if (status === "ready" && result?.status === "ready") setRequested(false);
  }, [requested, status, result, item.reference]);

  const blocked = item.status !== "ready";
  const denied =
    requested &&
    (status === "unavailable" ||
      (status === "ready" && result && result.status !== "ready"));
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.5}
      sx={{
        px: 1.5,
        py: 1,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "4px",
      }}
    >
      <Iconify
        icon={isPdf ? "solar:document-text-linear" : "solar:file-text-linear"}
        width={18}
        sx={{ color: "text.secondary", flexShrink: 0 }}
      />
      <Stack sx={{ minWidth: 0, flex: 1 }}>
        <Typography variant="body2" noWrap>
          {isPdf ? "PDF document" : "File"}
        </Typography>
        <Typography variant="caption" color="text.secondary" noWrap>
          {blocked
            ? unavailableLabels[item.status] || unavailableLabels.unavailable
            : denied
              ? unavailableLabels[result?.status] ||
                unavailableLabels.unavailable
              : "Preview unavailable · download to inspect"}
        </Typography>
      </Stack>
      <Button
        size="small"
        color="inherit"
        variant="outlined"
        disabled={blocked || (requested && status === "loading")}
        startIcon={
          <Iconify icon="solar:download-minimalistic-linear" width={14} />
        }
        onClick={() => (requested ? retry() : setRequested(true))}
        aria-label={`Download ${label}`}
      >
        Download
      </Button>
    </Stack>
  );
}
AttachmentFile.propTypes = AttachmentMedia.propTypes;
