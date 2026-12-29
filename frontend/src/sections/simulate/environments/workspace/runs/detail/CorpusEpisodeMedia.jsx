import PropTypes from "prop-types";
import { useEffect, useMemo, useState } from "react";
import {
  Box,
  Button,
  Chip,
  DialogContent,
  DialogTitle,
  IconButton,
  Stack,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";

const MAX_MEDIA_PAGES = 20;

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

function isSafePdfUrl(url) {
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
  return trimmed.startsWith("https://") || trimmed.startsWith("http://");
}

function stableMediaIdentity(url, artifactId) {
  if (typeof artifactId === "string" && artifactId.trim()) {
    return artifactId.trim().toLowerCase();
  }
  if (typeof url !== "string") return "";
  const trimmed = url.trim();
  const qIdx = trimmed.indexOf("?");
  const hIdx = trimmed.indexOf("#");
  let cut = trimmed.length;
  if (qIdx !== -1 && qIdx < cut) cut = qIdx;
  if (hIdx !== -1 && hIdx < cut) cut = hIdx;
  return trimmed.slice(0, cut);
}

function extractSafeMediaPages(rawPages) {
  if (!Array.isArray(rawPages) || rawPages.length === 0) return [];
  const byNumber = new Map();
  const limit = Math.min(rawPages.length, MAX_MEDIA_PAGES);
  for (let i = 0; i < limit; i += 1) {
    const entry = rawPages[i];
    if (!isPlainRecord(entry)) continue;
    const rawKind =
      typeof entry.kind === "string"
        ? entry.kind.trim().toLowerCase()
        : typeof entry.media_kind === "string"
          ? entry.media_kind.trim().toLowerCase()
          : "image";
    if (rawKind && rawKind !== "image") continue;
    const rawUrl = entry.url ?? entry.media_url;
    if (!isSafeMediaUrl(rawUrl, "image")) continue;
    const rawNum = entry.page_number;
    const pageNumber =
      typeof rawNum === "number" &&
      Number.isInteger(rawNum) &&
      rawNum >= 1 &&
      rawNum <= MAX_MEDIA_PAGES
        ? rawNum
        : i + 1;
    if (!byNumber.has(pageNumber)) {
      byNumber.set(pageNumber, {
        page_number: pageNumber,
        url: rawUrl.trim(),
        artifact_id:
          typeof entry.artifact_id === "string"
            ? entry.artifact_id.trim()
            : typeof entry.media_artifact_id === "string"
              ? entry.media_artifact_id.trim()
              : "",
        mime:
          typeof entry.mime === "string"
            ? entry.mime.trim()
            : typeof entry.media_mime === "string"
              ? entry.media_mime.trim()
              : "",
        kind: "image",
      });
    }
  }
  return Array.from(byNumber.values()).sort(
    (a, b) => a.page_number - b.page_number,
  );
}

/**
 * Reusable image / audio / multi-page document media preview for a synthetic corpus episode.
 * Used both in the full CorpusEpisodePanel (Replay & Actions) and inline
 * above the Transcript tab (`compact`).
 */
export default function CorpusEpisodeMedia({ corpusEpisode, compact = false }) {
  const [zoomed, setZoomed] = useState(false);
  const [pageIndex, setPageIndex] = useState(0);

  const isValidRecord = isPlainRecord(corpusEpisode);
  const mediaKind =
    isValidRecord && typeof corpusEpisode.media_kind === "string"
      ? corpusEpisode.media_kind.trim().toLowerCase()
      : null;

  const safePages = useMemo(
    () =>
      isValidRecord && mediaKind !== "audio"
        ? extractSafeMediaPages(corpusEpisode.media_pages)
        : [],
    [isValidRecord, mediaKind, corpusEpisode],
  );

  // P2-1: Key reset identity on stable artifact_id or query-stripped URL so rotating
  // presigned query parameters during live refetches never reset pageIndex or close zoom.
  const pagesSignature = useMemo(
    () =>
      safePages
        .map((p) => `${p.page_number}:${stableMediaIdentity(p.url, p.artifact_id)}`)
        .join("|"),
    [safePages],
  );
  const primaryMediaUrl =
    isValidRecord && isSafeMediaUrl(corpusEpisode.media_url, mediaKind)
      ? corpusEpisode.media_url.trim()
      : null;
  const primaryMediaIdentity = primaryMediaUrl
    ? stableMediaIdentity(
        primaryMediaUrl,
        corpusEpisode.media_artifact_id ?? corpusEpisode.artifact_id,
      )
    : "";

  useEffect(() => {
    setPageIndex(0);
    setZoomed(false);
  }, [primaryMediaIdentity, pagesSignature]);

  const isMultiPage = safePages.length > 1;
  const pageCount = safePages.length;
  const safeIndex = isMultiPage
    ? Math.min(pageIndex, Math.max(0, pageCount - 1))
    : 0;

  if (!isValidRecord) {
    return null;
  }

  const resolvedMediaUrl = isMultiPage
    ? safePages[safeIndex].url
    : primaryMediaUrl || (safePages.length === 1 ? safePages[0].url : null);
  if (!resolvedMediaUrl) {
    return null;
  }

  const caption =
    typeof corpusEpisode.caption === "string" && corpusEpisode.caption.trim()
      ? corpusEpisode.caption.trim()
      : null;
  const pdfUrl = isSafePdfUrl(corpusEpisode.pdf_url)
    ? corpusEpisode.pdf_url.trim()
    : null;
  const renderDownloadPdfButton = (testId = "corpus-download-pdf") =>
    pdfUrl ? (
      <Button
        component="a"
        href={pdfUrl}
        target="_blank"
        rel="noopener noreferrer"
        download
        size="small"
        variant="outlined"
        data-testid={testId}
        startIcon={<Iconify icon="solar:download-minimalistic-linear" width={14} />}
      >
        Download PDF
      </Button>
    ) : null;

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
            preload="metadata"
            src={resolvedMediaUrl}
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

  const canGoPrev = safeIndex > 0;
  const canGoNext = safeIndex < pageCount - 1;
  const goPrev = () => setPageIndex((prev) => Math.max(0, prev - 1));
  const goNext = () =>
    setPageIndex((prev) => Math.min(pageCount - 1, prev + 1));

  if (!isMultiPage) {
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
          <Stack direction="row" alignItems="center" spacing={0.5}>
            {renderDownloadPdfButton()}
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
            src={resolvedMediaUrl}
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

  // P2-2: Use actual page.page_number (handles sparse pages when an intermediate page is missing).
  const activePage = safePages[safeIndex];
  const activePageNumber = activePage.page_number;
  const isContiguousPages = safePages.every(
    (page, idx) => page.page_number === idx + 1,
  );
  const pageIndicatorText = isContiguousPages
    ? `Page ${activePageNumber} of ${pageCount}`
    : `Page ${activePageNumber} (${safeIndex + 1} of ${pageCount})`;
  const compactIndicatorText = isContiguousPages
    ? `${activePageNumber}/${pageCount}`
    : `p.${activePageNumber} (${safeIndex + 1}/${pageCount})`;
  const imageAlt = `${caption || "Corpus episode document"} — ${pageIndicatorText}`;

  // P2-6: Attach keyboard nav directly to the dialog and ignore modified/prevented events.
  const handleDialogKeyDown = (event) => {
    if (
      event.defaultPrevented ||
      event.altKey ||
      event.ctrlKey ||
      event.metaKey ||
      event.shiftKey
    ) {
      return;
    }
    if (event.key === "ArrowLeft") {
      event.preventDefault();
      goPrev();
    } else if (event.key === "ArrowRight") {
      event.preventDefault();
      goNext();
    }
  };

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
        flexWrap="wrap"
        gap={0.75}
        sx={{ mb: 0.75 }}
      >
        <Stack direction="row" alignItems="center" spacing={0.75}>
          <Typography variant="caption" color="text.secondary" fontWeight={600}>
            {caption || "Document input"}
          </Typography>
          {compact ? (
            <Chip
              size="small"
              variant="soft"
              label={`${pageCount} pages`}
              data-testid="corpus-page-count-badge"
            />
          ) : (
            <Typography
              variant="caption"
              color="text.secondary"
              aria-live="polite"
              data-testid="corpus-page-indicator"
            >
              {pageIndicatorText}
            </Typography>
          )}
        </Stack>

        <Stack direction="row" alignItems="center" spacing={0.5}>
          <IconButton
            size="small"
            aria-label="Previous page"
            data-testid="corpus-page-prev"
            disabled={!canGoPrev}
            onClick={goPrev}
          >
            <Iconify icon="solar:alt-arrow-left-linear" width={16} />
          </IconButton>
          {compact && (
            <Typography
              variant="caption"
              color="text.secondary"
              aria-live="polite"
              data-testid="corpus-page-indicator"
            >
              {compactIndicatorText}
            </Typography>
          )}
          <IconButton
            size="small"
            aria-label="Next page"
            data-testid="corpus-page-next"
            disabled={!canGoNext}
            onClick={goNext}
          >
            <Iconify icon="solar:alt-arrow-right-linear" width={16} />
          </IconButton>
          {renderDownloadPdfButton()}
          <Button
            size="small"
            variant="outlined"
            onClick={() => setZoomed(true)}
            startIcon={<Iconify icon="solar:magnifier-zoom-in-linear" width={14} />}
          >
            Zoom in
          </Button>
        </Stack>
      </Stack>

      {!compact && (
        <Stack
          direction="row"
          spacing={0.5}
          flexWrap="wrap"
          useFlexGap
          data-testid="corpus-page-pills"
          sx={{ mb: 0.75 }}
        >
          {safePages.map((page, idx) => {
            const isActive = idx === safeIndex;
            return (
              <Button
                key={page.page_number}
                size="small"
                variant="outlined"
                aria-label={`Page ${page.page_number}`}
                aria-current={isActive ? "step" : undefined}
                data-testid={`corpus-page-pill-${page.page_number}`}
                onClick={() => setPageIndex(idx)}
                sx={{
                  minWidth: 28,
                  bgcolor: isActive ? "action.selected" : "transparent",
                  borderColor: isActive ? "text.primary" : "divider",
                  color: "text.primary",
                }}
              >
                {page.page_number}
              </Button>
            );
          })}
        </Stack>
      )}

      <Box
        sx={{
          maxHeight: compact ? 220 : 360,
          overflow: "auto",
          borderRadius: 0.5,
          bgcolor: "background.neutral",
        }}
      >
        <Box
          component="img"
          src={resolvedMediaUrl}
          alt={imageAlt}
          data-testid="corpus-episode-image"
          sx={{
            display: "block",
            width: "100%",
            maxWidth: "100%",
            height: "auto",
            objectFit: "contain",
          }}
        />
      </Box>

      <ClosableDialog
        open={zoomed}
        onClose={() => setZoomed(false)}
        onKeyDown={handleDialogKeyDown}
        closeLabel="Close zoom viewer"
        maxWidth="lg"
        fullWidth
        data-testid="corpus-zoom-modal"
      >
        <DialogTitle sx={{ py: 1.5, px: 2 }}>
          <Stack
            direction="row"
            alignItems="center"
            justifyContent="space-between"
            spacing={1}
          >
            <Stack direction="row" alignItems="center" spacing={1}>
              <Typography variant="subtitle2">
                {caption || "Document input"}
              </Typography>
              <Typography
                variant="caption"
                color="text.secondary"
                aria-live="polite"
                data-testid="corpus-zoom-page-indicator"
              >
                {pageIndicatorText}
              </Typography>
            </Stack>
            <Stack direction="row" alignItems="center" spacing={0.5}>
              {renderDownloadPdfButton("corpus-zoom-download-pdf")}
              <IconButton
                size="small"
                aria-label="Previous page in zoom"
                data-testid="corpus-zoom-prev"
                disabled={!canGoPrev}
                onClick={goPrev}
              >
                <Iconify icon="solar:alt-arrow-left-linear" width={18} />
              </IconButton>
              <IconButton
                size="small"
                aria-label="Next page in zoom"
                data-testid="corpus-zoom-next"
                disabled={!canGoNext}
                onClick={goNext}
              >
                <Iconify icon="solar:alt-arrow-right-linear" width={18} />
              </IconButton>
            </Stack>
          </Stack>
        </DialogTitle>
        <DialogContent dividers sx={{ p: 2, bgcolor: "background.neutral" }}>
          <Stack spacing={1.5}>
            <Stack
              direction="row"
              spacing={0.5}
              flexWrap="wrap"
              useFlexGap
              data-testid="corpus-zoom-page-pills"
            >
              {safePages.map((page, idx) => {
                const isActive = idx === safeIndex;
                return (
                  <Button
                    key={page.page_number}
                    size="small"
                    variant="outlined"
                    aria-label={`Zoom page ${page.page_number}`}
                    aria-current={isActive ? "step" : undefined}
                    data-testid={`corpus-zoom-pill-${page.page_number}`}
                    onClick={() => setPageIndex(idx)}
                    sx={{
                      minWidth: 28,
                      bgcolor: isActive ? "action.selected" : "transparent",
                      borderColor: isActive ? "text.primary" : "divider",
                      color: "text.primary",
                    }}
                  >
                    {page.page_number}
                  </Button>
                );
              })}
            </Stack>
            <Box
              sx={{
                overflow: "auto",
                borderRadius: 0.5,
                bgcolor: "background.paper",
                border: "1px solid",
                borderColor: "divider",
              }}
            >
              <Box
                component="img"
                src={resolvedMediaUrl}
                alt={imageAlt}
                data-testid="corpus-zoom-image"
                sx={{
                  display: "block",
                  width: "100%",
                  height: "auto",
                  objectFit: "contain",
                }}
              />
            </Box>
          </Stack>
        </DialogContent>
      </ClosableDialog>
    </Box>
  );
}

CorpusEpisodeMedia.propTypes = {
  corpusEpisode: PropTypes.shape({
    media_kind: PropTypes.string,
    media_url: PropTypes.string,
    media_artifact_id: PropTypes.string,
    artifact_id: PropTypes.string,
    pdf_url: PropTypes.string,
    pdf_artifact_id: PropTypes.string,
    caption: PropTypes.string,
    media_pages: PropTypes.arrayOf(
      PropTypes.shape({
        page_number: PropTypes.number,
        url: PropTypes.string,
        media_url: PropTypes.string,
        mime: PropTypes.string,
        media_mime: PropTypes.string,
        kind: PropTypes.string,
        media_kind: PropTypes.string,
        artifact_id: PropTypes.string,
        media_artifact_id: PropTypes.string,
      }),
    ),
  }),
  compact: PropTypes.bool,
};
