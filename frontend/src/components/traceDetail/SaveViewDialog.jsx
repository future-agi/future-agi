/* eslint-disable react-refresh/only-export-components */
import React, { useState, useCallback } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Divider,
  IconButton,
  Popover,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";

const DEFAULT_SAMPLE_TRACE = {
  name: "chat_completion",
  status: "OK",
  input: "Summarize the quarterly report",
  output: "Revenue grew 18% YoY.",
  latency_ms: 420,
};

export function renderTraceTemplate(template, trace) {
  const source = trace && typeof trace === "object" ? trace : DEFAULT_SAMPLE_TRACE;
  const rawFallback = () => JSON.stringify(source, null, 2);
  if (typeof template !== "string" || !template.trim()) {
    return { rendered: rawFallback(), fallback: true };
  }
  try {
    let matchedAny = false;
    const rendered = template.replace(/\{\{\s*([a-zA-Z0-9_.-]+)\s*\}\}/g, (_m, path) => {
      const value = path.split(".").reduce((acc, part) => {
        if (acc && typeof acc === "object" && Object.hasOwn(acc, part)) {
          return acc[part];
        }
        return undefined;
      }, source);
      if (value === undefined) return "";
      matchedAny = true;
      return typeof value === "object" ? JSON.stringify(value) : String(value);
    });
    if (!rendered.trim() || (!matchedAny && template.includes("{{"))) {
      return { rendered: rawFallback(), fallback: true };
    }
    return { rendered, fallback: false };
  } catch {
    return { rendered: rawFallback(), fallback: true };
  }
}

const SaveViewPopover = ({
  anchorEl,
  open,
  onClose,
  onSave,
  isLoading,
  existingNames = [],
  sampleTrace = null,
}) => {
  const [name, setName] = useState("");
  const [showTemplate, setShowTemplate] = useState(false);
  const [template, setTemplate] = useState("");

  // Exact match — mirrors the backend's case-sensitive uniqueness check.
  const trimmed = name.trim();
  const isDuplicate =
    trimmed.length > 0 && existingNames.some((n) => n === trimmed);
  const trimmedTemplate = template.trim();
  const preview = showTemplate
    ? renderTraceTemplate(template, sampleTrace)
    : null;

  const handleSave = useCallback(() => {
    if (!trimmed || isDuplicate) return;
    if (trimmedTemplate) {
      onSave(trimmed, { customRendererTemplate: trimmedTemplate });
    } else {
      onSave(trimmed);
    }
    setName("");
    setTemplate("");
    setShowTemplate(false);
  }, [trimmed, isDuplicate, trimmedTemplate, onSave]);

  const handleClose = useCallback(() => {
    setName("");
    setTemplate("");
    setShowTemplate(false);
    onClose();
  }, [onClose]);

  return (
    <Popover
      open={open}
      anchorEl={anchorEl}
      onClose={handleClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
      transformOrigin={{ vertical: "top", horizontal: "right" }}
      slotProps={{
        paper: {
          sx: {
            width: 320,
            borderRadius: "8px",
            p: 1,
            mt: 0.5,
          },
        },
      }}
    >
      {/* Header */}
      <Box
        sx={{
          display: "flex",
          alignItems: "flex-start",
          gap: 0.5,
          px: 0.5,
          py: 0.25,
        }}
      >
        <Box sx={{ flex: 1 }}>
          <Typography
            sx={{
              fontSize: 12,
              fontWeight: 600,
              color: "text.primary",
              fontFamily: "'IBM Plex Sans', sans-serif",
              lineHeight: "22px",
            }}
          >
            Save view
          </Typography>
          <Typography
            sx={{
              fontSize: 12,
              color: "text.secondary",
              fontFamily: "'IBM Plex Sans', sans-serif",
              lineHeight: "18px",
            }}
          >
            Save your current trace view for quick access later.
          </Typography>
        </Box>
        <IconButton size="small" onClick={handleClose}>
          <Iconify icon="solar:close-linear" width={16} />
        </IconButton>
      </Box>

      <Divider sx={{ my: 1 }} />

      {/* Input */}
      <Box sx={{ px: 0.5, py: 0.25 }}>
        <TextField
          fullWidth
          size="small"
          label={
            <span>
              View Name
              <Box component="span" sx={{ color: "accent.fail" }}>
                *
              </Box>
            </span>
          }
          placeholder="Enter your view name"
          value={name}
          onChange={(e) => setName(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") handleSave();
          }}
          error={isDuplicate}
          helperText={
            isDuplicate ? "A view with this name already exists." : ""
          }
          autoFocus
          InputLabelProps={{
            sx: {
              fontSize: 12,
              fontWeight: 500,
              fontFamily: "'IBM Plex Sans', sans-serif",
              color: "text.secondary",
            },
          }}
          InputProps={{
            sx: {
              fontSize: 12,
              fontFamily: "'IBM Plex Sans', sans-serif",
              borderRadius: "4px",
            },
          }}
        />
        <Box sx={{ mt: 1 }}>
          <Button
            size="small"
            variant="text"
            onClick={() => setShowTemplate((v) => !v)}
            sx={{ px: 0, fontSize: 12, textTransform: "none" }}
          >
            {showTemplate ? "Hide custom renderer" : "Custom display template"}
          </Button>
          {showTemplate && (
            <Box sx={{ mt: 0.75 }} data-testid="custom-renderer-editor">
              <TextField
                fullWidth
                multiline
                minRows={2}
                size="small"
                label="Display template"
                placeholder="e.g. {{name}} ({{status}}): {{output}}"
                value={template}
                onChange={(e) => setTemplate(e.target.value)}
                inputProps={{ "data-testid": "custom-renderer-template-input" }}
              />
              <Box
                data-testid="custom-renderer-preview"
                sx={{
                  mt: 0.75,
                  p: 1,
                  borderRadius: "4px",
                  bgcolor: "background.neutral",
                  fontSize: 11,
                  fontFamily: "monospace",
                  whiteSpace: "pre-wrap",
                  wordBreak: "break-word",
                }}
              >
                <Typography
                  variant="caption"
                  color="text.secondary"
                  display="block"
                  sx={{ mb: 0.25 }}
                >
                  {preview?.fallback
                    ? "Preview (raw trace fallback)"
                    : "Live preview"}
                </Typography>
                {preview?.rendered}
              </Box>
            </Box>
          )}
        </Box>
      </Box>

      <Divider sx={{ mt: 1.5, mb: 0.5 }} />

      {/* Actions */}
      <Box
        sx={{
          display: "flex",
          justifyContent: "flex-end",
          gap: 1,
          px: 0.5,
          pb: 0.5,
        }}
      >
        <Button
          size="small"
          variant="outlined"
          onClick={handleClose}
          sx={{
            fontFamily: "'IBM Plex Sans', sans-serif",
            borderColor: "text.disabled",
            color: "text.primary",
          }}
        >
          Cancel
        </Button>
        <Button
          size="small"
          variant="contained"
          onClick={handleSave}
          disabled={!trimmed || isDuplicate || isLoading}
          sx={{
            fontFamily: "'IBM Plex Sans', sans-serif",
            "&.Mui-disabled": {
              bgcolor: "text.disabled",
              color: "background.paper",
            },
          }}
        >
          Save view
        </Button>
      </Box>
    </Popover>
  );
};

SaveViewPopover.propTypes = {
  anchorEl: PropTypes.any,
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  onSave: PropTypes.func.isRequired,
  isLoading: PropTypes.bool,
  existingNames: PropTypes.arrayOf(PropTypes.string),
  sampleTrace: PropTypes.object,
};

export default React.memo(SaveViewPopover);
