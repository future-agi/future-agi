import React, { useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import {
  extractDashboardImportErrorMessage,
  parseAndValidateDashboardImportJson,
} from "./dashboardExportImport";

export default function ImportDashboardDialog({
  open,
  onClose,
  onImport,
  isImporting = false,
}) {
  const fileInputRef = useRef(null);
  const [rawJson, setRawJson] = useState("");
  const [selectedFilename, setSelectedFilename] = useState("");
  const [fileReadError, setFileReadError] = useState("");
  const [serverError, setServerError] = useState("");

  const validation = useMemo(() => {
    if (!rawJson.trim()) return null;
    return parseAndValidateDashboardImportJson(rawJson);
  }, [rawJson]);

  const resetState = () => {
    setRawJson("");
    setSelectedFilename("");
    setFileReadError("");
    setServerError("");
    if (fileInputRef.current) {
      fileInputRef.current.value = "";
    }
  };

  const handleClose = () => {
    if (isImporting) return;
    resetState();
    onClose();
  };

  const handleFileChange = async (event) => {
    const file = event.target.files?.[0];
    if (!file) return;
    setFileReadError("");
    setServerError("");
    setSelectedFilename(file.name);
    try {
      const text = await file.text();
      setRawJson(text);
    } catch {
      setFileReadError("Could not read the selected file. Please try again.");
    }
  };

  const handleSubmit = async () => {
    const checked = parseAndValidateDashboardImportJson(rawJson);
    if (!checked.ok) {
      setServerError("");
      return;
    }
    setServerError("");
    try {
      await onImport(checked.payload);
      resetState();
      onClose();
    } catch (err) {
      setServerError(extractDashboardImportErrorMessage(err));
    }
  };

  const canSubmit = Boolean(validation?.ok) && !isImporting;

  return (
    <ClosableDialog
      open={open}
      onClose={handleClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 680 } }}
      fullWidth
    >
      <DialogTitle sx={{ pb: 0 }}>
        <Typography variant="h6" fontWeight="fontWeightSemiBold">
          Import Dashboard JSON
        </Typography>
        <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5 }}>
          Upload or paste a versioned dashboard export JSON file to create a new
          dashboard in this workspace.
        </Typography>
      </DialogTitle>

      <DialogContent sx={{ pt: "16px !important" }}>
        <Stack spacing={2}>
          <Stack direction="row" alignItems="center" spacing={1.5}>
            <input
              ref={fileInputRef}
              type="file"
              accept=".json,application/json"
              aria-label="Upload dashboard JSON file"
              style={{ display: "none" }}
              onChange={handleFileChange}
            />
            <Button
              variant="outlined"
              size="small"
              startIcon={<Iconify icon="solar:upload-linear" width={16} />}
              onClick={() => fileInputRef.current?.click()}
              disabled={isImporting}
            >
              Upload JSON file
            </Button>
            {selectedFilename && (
              <Typography variant="caption" color="text.secondary" noWrap>
                {selectedFilename}
              </Typography>
            )}
          </Stack>

          <Box>
            <Typography
              variant="body2"
              fontWeight="fontWeightSemiBold"
              sx={{ mb: 0.5 }}
            >
              Dashboard JSON
            </Typography>
            <TextField
              aria-label="Dashboard JSON"
              placeholder='{"schema_version": 1, "dashboard": {"name": "Latency Overview", "widgets": []}}'
              value={rawJson}
              onChange={(e) => {
                setRawJson(e.target.value);
                setFileReadError("");
                setServerError("");
              }}
              multiline
              minRows={8}
              maxRows={14}
              fullWidth
              size="small"
              disabled={isImporting}
              sx={{
                "& textarea": {
                  fontFamily: "monospace",
                  fontSize: "12px",
                },
              }}
            />
          </Box>

          {fileReadError && <Alert severity="error">{fileReadError}</Alert>}

          {validation && !validation.ok && (
            <Alert severity="error">{validation.error}</Alert>
          )}

          {serverError && <Alert severity="error">{serverError}</Alert>}

          {validation?.ok && (
            <Box
              sx={{
                p: 1.5,
                borderRadius: 1,
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.neutral",
              }}
            >
              <Stack spacing={0.5}>
                <Typography
                  variant="body2"
                  fontWeight="fontWeightSemiBold"
                  color="text.primary"
                >
                  {validation.summary.name}
                </Typography>
                {validation.summary.description && (
                  <Typography variant="caption" color="text.secondary">
                    {validation.summary.description}
                  </Typography>
                )}
                <Typography variant="caption" color="text.secondary">
                  Schema v{validation.summary.schemaVersion} &middot;{" "}
                  {validation.summary.widgetCount} widget
                  {validation.summary.widgetCount === 1 ? "" : "s"}
                </Typography>
              </Stack>
            </Box>
          )}
        </Stack>
      </DialogContent>

      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button
          variant="text"
          color="inherit"
          onClick={handleClose}
          disabled={isImporting}
        >
          Cancel
        </Button>
        <Button
          variant="contained"
          color="primary"
          onClick={handleSubmit}
          disabled={!canSubmit}
          startIcon={
            isImporting ? (
              <CircularProgress size={16} color="inherit" />
            ) : (
              <Iconify icon="solar:import-linear" width={16} />
            )
          }
        >
          {isImporting ? "Importing..." : "Import Dashboard"}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

ImportDashboardDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  onImport: PropTypes.func.isRequired,
  isImporting: PropTypes.bool,
};
