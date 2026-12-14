import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Dialog,
  DialogTitle,
  DialogContent,
  DialogActions,
  Button,
  TextField,
  Stack,
  Alert,
  Typography,
  IconButton,
  InputAdornment,
  Chip,
  Autocomplete,
} from "@mui/material";
import Iconify from "src/components/iconify";
import OneTimeSecretField from "src/components/one-time-secret-field";
import { copyToClipboard } from "src/utils/copyToClipboard";
import { useCreateApiKey } from "./hooks/useApiKeys";
import { useGatewayContext } from "../context/useGatewayContext";
import { resolveGatewayKeyBaseUrl } from "../utils/gatewayKeyBaseUrl";

const CreateKeyDialog = ({ open, onClose, gatewayId, baseUrl: baseUrlProp, hosted = false }) => {
  const gatewayCtx = useGatewayContext?.() || {};
  const resolvedBaseUrl = resolveGatewayKeyBaseUrl(
    baseUrlProp ?? gatewayCtx?.baseUrl ?? gatewayCtx?.gateway?.baseUrl ?? "",
    { hosted },
  );
  const [step, setStep] = useState("form"); // "form" | "success"
  const [name, setName] = useState("");
  const [owner, setOwner] = useState("");
  const [allowedModels, setAllowedModels] = useState([]);
  const [allowedProviders, setAllowedProviders] = useState([]);
  const [createdKey, setCreatedKey] = useState("");
  const [copied, setCopied] = useState(false);
  const [copiedBaseUrl, setCopiedBaseUrl] = useState(false);

  const createMutation = useCreateApiKey();

  const resetForm = () => {
    setStep("form");
    setName("");
    setOwner("");
    setAllowedModels([]);
    setAllowedProviders([]);
    setCreatedKey("");
    setCopied(false);
  };

  const handleClose = () => {
    resetForm();
    onClose();
  };

  const handleCreate = () => {
    createMutation.mutate(
      {
        gateway_id: gatewayId,
        name,
        owner,
        allowed_models: allowedModels,
        allowed_providers: allowedProviders,
      },
      {
        onSuccess: (result) => {
          setCreatedKey(result?.key || "");
          setStep("success");
        },
      },
    );
  };

  const handleCopy = async () => {
    const ok = await copyToClipboard(createdKey);
    if (!ok) return;
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  const handleCopyBaseUrl = async () => {
    const ok = await copyToClipboard(resolvedBaseUrl.url);
    if (!ok) return;
    setCopiedBaseUrl(true);
    setTimeout(() => setCopiedBaseUrl(false), 2000);
  };

  if (step === "success") {
    return (
      <Dialog
        open={open}
        onClose={handleClose}
        maxWidth={false}
        PaperProps={{ sx: { maxWidth: 720 } }}
        fullWidth
      >
        <DialogTitle>API Key Created</DialogTitle>
        <DialogContent>
          <Stack spacing={2} mt={1}>
            <Alert severity="warning">
              Copy this key now. It will not be shown again.
            </Alert>
            <OneTimeSecretField
              fullWidth
              size="small"
              value={createdKey}
              InputProps={{
                readOnly: true,
                sx: { fontFamily: "monospace", fontSize: "0.875rem" },
                endAdornment: (
                  <InputAdornment position="end">
                    <IconButton onClick={handleCopy} size="small" aria-label="Copy API key">
                      {copied ? (
                        <Iconify
                          icon="solar:check-linear"
                          sx={{ color: "success.main" }}
                        />
                      ) : (
                        <Iconify icon="solar:copy-linear" />
                      )}
                    </IconButton>
                  </InputAdornment>
                ),
              }}
            />
            <TextField
              fullWidth
              size="small"
              label="Base URL (OpenAI-compatible)"
              value={resolvedBaseUrl.url}
              helperText={resolvedBaseUrl.note || undefined}
              InputProps={{
                readOnly: true,
                sx: { fontFamily: "monospace", fontSize: "0.875rem" },
                endAdornment: (
                  <InputAdornment position="end">
                    <IconButton
                      aria-label="Copy base URL"
                      onClick={handleCopyBaseUrl}
                      size="small"
                    >
                      {copiedBaseUrl ? (
                        <Iconify
                          icon="solar:check-linear"
                          sx={{ color: "success.main" }}
                        />
                      ) : (
                        <Iconify icon="solar:copy-linear" />
                      )}
                    </IconButton>
                  </InputAdornment>
                ),
              }}
            />
            <Typography variant="body2" color="text.secondary">
              <strong>Name:</strong> {name}
              {owner && (
                <>
                  {" "}
                  &middot; <strong>Owner:</strong> {owner}
                </>
              )}
            </Typography>
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button size="small" variant="contained" onClick={handleClose}>
            Done
          </Button>
        </DialogActions>
      </Dialog>
    );
  }

  return (
    <Dialog
      open={open}
      onClose={handleClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 720 } }}
      fullWidth
    >
      <DialogTitle>Create API Key</DialogTitle>
      <DialogContent>
        <Stack spacing={2.5} mt={1}>
          <TextField
            label="Name"
            fullWidth
            required
            size="small"
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="e.g., production-key"
          />
          <TextField
            label="Owner"
            fullWidth
            size="small"
            value={owner}
            onChange={(e) => setOwner(e.target.value)}
            placeholder="e.g., team-backend"
          />
          <Autocomplete
            multiple
            freeSolo
            size="small"
            options={[]}
            value={allowedModels}
            onChange={(_, val) => setAllowedModels(val)}
            renderTags={(value, getTagProps) =>
              value.map((option, index) => (
                <Chip
                  label={option}
                  size="small"
                  {...getTagProps({ index })}
                  key={option}
                />
              ))
            }
            renderInput={(params) => (
              <TextField
                {...params}
                label="Allowed Models"
                placeholder="Type model name + Enter (empty = all)"
                helperText="Leave empty to allow all models"
              />
            )}
          />
          <Autocomplete
            multiple
            freeSolo
            size="small"
            options={[]}
            value={allowedProviders}
            onChange={(_, val) => setAllowedProviders(val)}
            renderTags={(value, getTagProps) =>
              value.map((option, index) => (
                <Chip
                  label={option}
                  size="small"
                  {...getTagProps({ index })}
                  key={option}
                />
              ))
            }
            renderInput={(params) => (
              <TextField
                {...params}
                label="Allowed Providers"
                placeholder="Type provider name + Enter (empty = all)"
                helperText="Leave empty to allow all providers"
              />
            )}
          />
          {createMutation.isError && (
            <Alert severity="error">
              {createMutation.error?.message ||
                createMutation.error?.result ||
                "Failed to create key"}
            </Alert>
          )}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={handleClose}>Cancel</Button>
        <Button
          variant="contained"
          onClick={handleCreate}
          disabled={!name.trim() || createMutation.isPending}
        >
          {createMutation.isPending ? "Creating..." : "Create"}
        </Button>
      </DialogActions>
    </Dialog>
  );
};

CreateKeyDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  gatewayId: PropTypes.string,
  baseUrl: PropTypes.string,
  hosted: PropTypes.bool,
};

export default CreateKeyDialog;
