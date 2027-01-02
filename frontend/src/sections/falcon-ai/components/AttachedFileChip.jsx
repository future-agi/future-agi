import React, { useRef } from "react";
import PropTypes from "prop-types";
import { enqueueSnackbar } from "notistack";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";
import IconButton from "@mui/material/IconButton";
import Iconify from "src/components/iconify";
import { downloadFile } from "../hooks/useFalconAPI";

function formatFileSize(bytes) {
  if (!bytes || bytes === 0) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function getFileIcon(contentType) {
  if (!contentType) return "solar:document-text-linear";
  if (contentType.startsWith("image/")) return "solar:gallery-linear";
  if (contentType === "application/pdf") return "mdi:file-pdf-box";
  if (contentType === "application/json") return "solar:code-linear";
  if (contentType.includes("spreadsheet") || contentType === "text/csv")
    return "mdi:file-table-outline";
  if (contentType.includes("wordprocessing")) return "mdi:file-word-outline";
  if (contentType === "text/html") return "mdi:language-html5";
  if (contentType === "text/markdown") return "mdi:language-markdown-outline";
  return "solar:document-text-linear";
}

export default function AttachedFileChip({ file, onRemove, readOnly }) {
  const isDownloading = useRef(false);

  const handleClick = async () => {
    if (!file.url || isDownloading.current) return;
    isDownloading.current = true;
    try {
      await downloadFile(file);
    } catch {
      enqueueSnackbar("Could not download the file. Please try again.", {
        variant: "error",
      });
    } finally {
      isDownloading.current = false;
    }
  };

  const truncatedName =
    file.name && file.name.length > 28
      ? `${file.name.slice(0, 24)}...${file.name.slice(file.name.lastIndexOf("."))}`
      : file.name;

  const hasLoadError = Boolean(file.load_error);
  const isSkipped = Boolean(file.skipped);
  const hasNotice = hasLoadError || isSkipped;
  const noticeLabel = isSkipped
    ? "Skipped"
    : hasLoadError
      ? "Could not load"
      : null;
  const noticeTitle = isSkipped
    ? "Image skipped: over the attachment limit for one message"
    : hasLoadError
      ? "Image could not be loaded"
      : undefined;

  return (
    <Box
      onClick={handleClick}
      title={noticeTitle}
      sx={{
        display: "inline-flex",
        alignItems: "center",
        gap: 0.75,
        px: 1.25,
        py: 0.5,
        borderRadius: "8px",
        bgcolor: "background.neutral",
        border: "1px solid",
        borderColor: hasLoadError
          ? "error.main"
          : isSkipped
            ? "warning.main"
            : "divider",
        cursor: file.url ? "pointer" : "default",
        transition: "background-color 0.15s ease",
        "&:hover": {
          bgcolor: "action.hover",
        },
        maxWidth: hasNotice ? 300 : 240,
      }}
    >
      <Iconify
        icon={
          hasNotice
            ? "solar:danger-triangle-linear"
            : getFileIcon(file.content_type)
        }
        width={14}
        sx={{
          color: hasLoadError
            ? "error.main"
            : isSkipped
              ? "warning.main"
              : "text.secondary",
          flexShrink: 0,
        }}
      />
      <Typography
        sx={{
          fontSize: 11,
          lineHeight: 1.4,
          color: "text.primary",
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap",
        }}
      >
        {truncatedName}
      </Typography>
      <Typography
        sx={{
          fontSize: 11,
          color: "text.disabled",
          flexShrink: 0,
        }}
      >
        {formatFileSize(file.size)}
      </Typography>
      {noticeLabel && (
        <Typography
          component="span"
          sx={{
            fontSize: 11,
            fontWeight: 600,
            color: hasLoadError ? "error.main" : "warning.main",
            flexShrink: 0,
          }}
        >
          {noticeLabel}
        </Typography>
      )}
      {!readOnly && onRemove && (
        <IconButton
          size="small"
          onClick={(e) => {
            e.stopPropagation();
            onRemove(file.id);
          }}
          sx={{
            ml: -0.25,
            color: "text.disabled",
            "&:hover": { color: "text.secondary" },
          }}
        >
          <Iconify icon="solar:close-linear" width={13} />
        </IconButton>
      )}
    </Box>
  );
}

AttachedFileChip.propTypes = {
  file: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string.isRequired,
    size: PropTypes.number,
    content_type: PropTypes.string,
    url: PropTypes.string,
    load_error: PropTypes.bool,
    skipped: PropTypes.bool,
  }).isRequired,
  onRemove: PropTypes.func,
  readOnly: PropTypes.bool,
};
