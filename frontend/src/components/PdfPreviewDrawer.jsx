import ExternalContentFrame from "src/components/external-content/ExternalContentFrame";
import {
  Box,
  Button,
  Drawer,
  Typography,
  IconButton,
  Stack,
} from "@mui/material";
import Section from "src/components/section";
import { LoadingScreen } from "src/components/loading-screen";
import React, { useState, useEffect, useRef } from "react";
import PdfDocumentPreview from "./PdfDocumentPreview";
import { usePdfPreviewStoreShallow } from "src/utils/CommonStores/pdfPreviewStore";
import Iconify from "./iconify";
import SvgColor from "./svg-color";

import logger from "src/utils/logger";
import { replayBlockProps } from "src/utils/replay-block";
import { notePreviewedDocument } from "src/utils/replay-link-events";
import { safeDocumentUrl } from "src/utils/safeDocumentUrl";
import {
  COVERED_DRAWER_SX,
  useDrawerCovered,
} from "src/hooks/use-drawer-stack";
import { getFileIcon } from "src/sections/knowledge-base/sheet-view/icons";
import { errorMessages } from "./common";

const TEXT_PREVIEW_TYPES = new Set(["txt", "text", "md"]);
const OFFICE_PREVIEW_TYPES = new Set(["doc", "docx", "rtf"]);
const IMAGE_PREVIEW_TYPES = new Set([
  "png",
  "jpg",
  "jpeg",
  "webp",
  "gif",
  "svg",
  "bmp",
]);
const SUPPORTED_PREVIEW_TYPES = new Set([
  "pdf",
  ...TEXT_PREVIEW_TYPES,
  ...OFFICE_PREVIEW_TYPES,
  ...IMAGE_PREVIEW_TYPES,
]);

const saveFile = (href, name) => {
  const link = document.createElement("a");
  link.href = href;
  link.download = name || "download";
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
};

const PdfPreviewDrawer = () => {
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [textContent, setTextContent] = useState("");
  const { openPdfPreviewDrawer, closePreview } = usePdfPreviewStoreShallow(
    (state) => ({
      openPdfPreviewDrawer: state.openPdfPreviewDrawer,
      closePreview: state.closePreview,
    }),
  );

  const isOpen = Boolean(openPdfPreviewDrawer);
  const covered = useDrawerCovered(isOpen);
  // Everything below loads, saves or opens this address, never the raw one.
  const fileUrl = safeDocumentUrl(openPdfPreviewDrawer?.url);
  const name = openPdfPreviewDrawer?.name;
  const type = openPdfPreviewDrawer?.type;
  const isPublic = openPdfPreviewDrawer?.isPublic;

  const fetchedUrlsRef = useRef();

  // The preview loads the document from its address, so Sentry replaces the
  // address in what it sends while the preview is open and, for the most
  // recent previews, after it closes (replay-link-events.js).
  useEffect(() => notePreviewedDocument(fileUrl), [fileUrl]);

  const handleCustomDownload = async () => {
    if (!fileUrl) return;
    // The browser already holds a blob: document, so it is saved directly. It
    // has the app's origin, so it is never opened as a page.
    if (fileUrl.startsWith("blob:")) {
      saveFile(fileUrl, name);
      return;
    }
    try {
      const response = await fetch(fileUrl);
      const blob = await response.blob();
      const url = window.URL.createObjectURL(blob);
      saveFile(url, name);
      window.URL.revokeObjectURL(url);
    } catch (error) {
      logger.error("Download failed:", error);
      window.open(fileUrl, "_blank", "noopener,noreferrer");
    }
  };

  useEffect(() => {
    if (!isOpen) {
      setLoading(false);
      setError(null);
      return;
    }

    if (!fileUrl) {
      setLoading(false);
      setError(
        errorMessages.notAccessible ||
          "The file is not accessible or has been moved.",
      );
      return;
    }

    const lowerType = type?.toLowerCase();
    if (!SUPPORTED_PREVIEW_TYPES.has(lowerType)) {
      setLoading(false);
      setError(
        errorMessages.formatNotSupported ||
          "This file format is not supported.",
      );
      return;
    }

    if (
      TEXT_PREVIEW_TYPES.has(lowerType) &&
      fetchedUrlsRef.current === fileUrl
    ) {
      setLoading(false);
      setError(null);
      return;
    }

    setError(null);

    if (TEXT_PREVIEW_TYPES.has(lowerType)) {
      setLoading(true);
      setTextContent("");
      fetchTextContent(fileUrl);
    } else if (lowerType === "pdf" || IMAGE_PREVIEW_TYPES.has(lowerType)) {
      // Wait for PdfDocumentPreview or image onLoad / onError to clear loading state.
      setLoading(true);
    } else {
      setLoading(false);
    }
  }, [fileUrl, type, isOpen]);

  useEffect(() => {
    return () => {
      fetchedUrlsRef.current = null;
      closePreview?.();
    };
  }, []);

  const fetchTextContent = async (targetUrl) => {
    try {
      const response = await fetch(targetUrl);
      if (!response.ok) {
        setError(
          errorMessages.notAccessible ||
            "The file is not accessible or has been moved.",
        );
        setLoading(false);
        return;
      }
      const text = await response.text();
      fetchedUrlsRef.current = targetUrl;
      setTextContent(text);
      setLoading(false);
    } catch (err) {
      logger.error("Failed to fetch text:", err);
      setError(
        errorMessages.networkError ||
          "Network error occurred while loading the file.",
      );
      setLoading(false);
    }
  };

  const renderPreview = () => {
    if (!fileUrl) return null;

    const lowerType = type?.toLowerCase();

    switch (lowerType) {
      case "pdf":
        return (
          <Box sx={{ height: "100%", backgroundColor: "background.paper" }}>
            <PdfDocumentPreview
              key={fileUrl}
              fileUrl={fileUrl}
              hideError
              onLoad={() => setLoading(false)}
              onError={() => {
                setLoading(false);
                setError(errorMessages.generic || "Failed to load Resource");
              }}
            />
          </Box>
        );

      case "txt":
      case "text":
      case "md":
        return (
          <Box
            sx={{
              height: "100%",
              overflow: "auto",
              backgroundColor: "background.neutral",
              p: 3,
            }}
          >
            <Section
              {...replayBlockProps()}
              variant="panel"
              sx={{
                width: "100%",
                maxWidth: 900,
                margin: "0 auto",
                p: 4,
                bgcolor: "background.paper",
                fontFamily: "monospace",
                fontSize: "11px",
                lineHeight: 1.8,
                whiteSpace: "pre-wrap",
                wordBreak: "break-word",
                overflowWrap: "break-word",
              }}
            >
              {textContent || "No content to display"}
            </Section>
          </Box>
        );

      case "doc":
      case "docx":
      case "rtf":
        if (!isPublic || fileUrl.startsWith("blob:") || lowerType === "rtf") {
          return (
            <Box
              sx={{
                height: "100%",
                display: "flex",
                justifyContent: "center",
                alignItems: "center",
                backgroundColor: "background.neutral",
                p: 3,
              }}
            >
              <Section
                variant="panel"
                sx={{
                  p: 4,
                  maxWidth: 480,
                  width: "100%",
                  textAlign: "center",
                  bgcolor: "background.paper",
                }}
              >
                <Box sx={{ mb: 2.5, display: "flex", justifyContent: "center" }}>
                  <Box
                    component="img"
                    src={getFileIcon(lowerType, "docx")}
                    alt="Document icon"
                    sx={{ width: 64, height: 64 }}
                  />
                </Box>
                <Typography variant="m3" fontWeight={600} sx={{ mb: 1 }}>
                  Preview unavailable for this file type
                </Typography>
                <Typography
                  variant="body2"
                  color="text.secondary"
                  sx={{ mb: 3 }}
                >
                  Word and rich-text documents (.doc, .docx, .rtf) are kept off
                  external viewers to protect your files. Download the document
                  to view it locally.
                </Typography>
                <Button
                  variant="contained"
                  color="primary"
                  onClick={handleCustomDownload}
                  startIcon={
                    <Iconify icon="solar:download-minimalistic-linear" />
                  }
                >
                  Download file
                </Button>
              </Section>
            </Box>
          );
        }

        return (
          <div style={{ position: "relative", height: "100%" }}>
            {/* The viewer address holds the document URL, so replay records
                the frame as a blocked box. */}
            <ExternalContentFrame
              title="Office document preview"
              {...replayBlockProps()}
              src={`https://view.officeapps.live.com/op/embed.aspx?src=${encodeURIComponent(fileUrl)}`}
              style={{ width: "100%", height: "100%", border: "none" }}
            />

            <div
              style={{
                position: "absolute",
                bottom: 0,
                left: 0,
                right: 0,
                height: "30px",
                background: "var(--bg-paper)",
                pointerEvents: "none",
              }}
            />
          </div>
        );

      case "png":
      case "jpg":
      case "jpeg":
      case "webp":
      case "gif":
      case "svg":
      case "bmp":
        return (
          <Box
            sx={{
              height: "100%",
              width: "100%",
              display: "flex",
              justifyContent: "center",
              alignItems: "center",
              backgroundColor: "background.neutral",
              p: 2,
              overflow: "auto",
            }}
          >
            <Box
              component="img"
              {...replayBlockProps()}
              src={fileUrl}
              alt={name || "Image preview"}
              sx={{
                maxWidth: "100%",
                maxHeight: "100%",
                objectFit: "contain",
                borderRadius: 1,
                boxShadow: (theme) =>
                  theme.customShadows?.z24 || theme.shadows[24],
              }}
              onLoad={() => setLoading(false)}
              onError={() => {
                setLoading(false);
                setError("Failed to load image");
              }}
            />
          </Box>
        );

      default:
        return null;
    }
  };

  const normalizedType =
    typeof type === "string" &&
    type.trim() &&
    type.trim().toLowerCase() !== "unknown"
      ? type.trim().toLowerCase()
      : "";
  const drawerTitle = !name
    ? "File Preview"
    : normalizedType && !name.toLowerCase().endsWith(`.${normalizedType}`)
      ? `${name}.${normalizedType}`
      : name;

  return (
    <Drawer
      open={Boolean(openPdfPreviewDrawer)}
      onClose={closePreview}
      anchor="right"
      sx={{
        "& .MuiDrawer-paper": {
          width: { xs: "100%", sm: 960, md: 960 },
          backgroundColor: "background.paper",
        },
        ...(covered && COVERED_DRAWER_SX),
      }}
      ModalProps={{
        BackdropProps: {
          style: { backgroundColor: "transparent" },
        },
      }}
    >
      <Box
        height="100%"
        display="flex"
        flexDirection="column"
        bgcolor="background.paper"
      >
        <Box
          p={2}
          borderBottom="1px solid var(--border-default)"
          display="flex"
          justifyContent="space-between"
          alignItems="center"
          bgcolor="background.paper"
        >
          <Box
            sx={{
              display: "flex",
              flexDirection: "row",
              justifyContent: "flex-start",
              alignItems: "center",
              gap: 1.5,
            }}
          >
            <Box
              component={"img"}
              sx={{
                height: "20px",
                width: "20px",
              }}
              alt="document icon"
              src={getFileIcon(type?.toLowerCase())}
            />
            <Typography
              variant="m3"
              fontWeight={600}
              noWrap
              sx={{ flex: 1, mr: 2 }}
            >
              {drawerTitle}
            </Typography>
          </Box>

          <Box display="flex" gap={1} alignItems="center">
            <IconButton
              size="small"
              onClick={handleCustomDownload}
              disabled={!fileUrl}
              title="Download file"
            >
              <SvgColor
                src="/assets/icons/action_buttons/ic_download.svg"
                sx={{
                  width: 18,
                  height: 18,
                  color: "text.primary",
                }}
              />
            </IconButton>

            <IconButton size="small" onClick={closePreview} title="Close">
              <Iconify icon="solar:close-linear" />
            </IconButton>
          </Box>
        </Box>

        <Box flex={1} position="relative" overflow="hidden">
          {loading && (
            <Box
              position="absolute"
              top={0}
              left={0}
              right={0}
              bottom={0}
              display="flex"
              justifyContent="center"
              alignItems="center"
              bgcolor="background.paper"
              zIndex={1}
            >
              <LoadingScreen variant="orbit" message="Loading preview..." />
            </Box>
          )}

          {error && !loading && (
            <Box
              position="absolute"
              top={0}
              left={0}
              right={0}
              bottom={0}
              display="flex"
              justifyContent="center"
              alignItems="center"
              bgcolor="background.paper"
              zIndex={1}
            >
              <Stack
                spacing={2}
                display="flex"
                flexDirection="column"
                alignItems="center"
                justifyContent="center"
              >
                <Box
                  sx={{
                    borderRadius: "100%",

                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                  }}
                >
                  <img
                    src="/assets/errorfallback/something_went_wrong.svg"
                    alt=""
                    style={{
                      width: "200px",
                      height: "200px",
                    }}
                  />
                </Box>

                <Stack
                  spacing={0.25}
                  textAlign="center"
                  display={"flex"}
                  alignItems={"center"}
                >
                  <Typography variant="m3" fontWeight="fontWeightMedium">
                    Unable to preview this document
                  </Typography>

                  <Typography variant="s1" fontWeight="fontWeightRegular">
                    {typeof error === "string" && error.trim()
                      ? error
                      : "We couldn’t load the document preview. The file may be unsupported, unavailable, or temporarily inaccessible."}
                  </Typography>
                </Stack>
              </Stack>
            </Box>
          )}

          <Box height="100%">{renderPreview()}</Box>
        </Box>
      </Box>
    </Drawer>
  );
};

export default PdfPreviewDrawer;
