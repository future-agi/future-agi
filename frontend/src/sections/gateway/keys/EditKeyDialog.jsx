import React, { useState, useEffect } from "react";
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
  Chip,
  Autocomplete,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { useUpdateApiKey } from "./hooks/useApiKeys";
import KeyAccessPreview from "./KeyAccessPreview";

const PATTERN_HELP =
  "Use * as a wildcard and a leading - to exclude; an exclude wins.";

const sameList = (a, b) => {
  const other = b || [];
  return (
    a.length === other.length &&
    a.every((value, index) => value === other[index])
  );
};

const EditKeyDialog = ({ open, onClose, keyData }) => {
  const [name, setName] = useState("");
  const [owner, setOwner] = useState("");
  const [allowedModels, setAllowedModels] = useState([]);
  const [allowedProviders, setAllowedProviders] = useState([]);
  // The key whose rules the fields hold; the preview waits for it so it never
  // runs on the initial or a previous session's lists.
  const [syncedKeyId, setSyncedKeyId] = useState(null);

  const updateMutation = useUpdateApiKey();

  useEffect(() => {
    if (keyData && open) {
      setName(keyData.name || "");
      setOwner(keyData.owner || "");
      setAllowedModels(keyData.allowedModels || []);
      setAllowedProviders(keyData.allowedProviders || []);
      setSyncedKeyId(keyData.id);
    } else if (!open) {
      setSyncedKeyId(null);
    }
  }, [keyData, open]);

  const handleSave = () => {
    const payload = { keyId: keyData.id, name, owner };
    // Send a list only when it changed, so a key saved before pattern
    // validation can still be renamed without rewriting its rules.
    if (!sameList(allowedModels, keyData.allowedModels)) {
      payload.allowed_models = allowedModels;
    }
    if (!sameList(allowedProviders, keyData.allowedProviders)) {
      payload.allowed_providers = allowedProviders;
    }
    updateMutation.mutate(payload, {
      onSuccess: () => {
        enqueueSnackbar("API key updated", { variant: "success" });
        onClose();
      },
      onError: () => {
        enqueueSnackbar("Failed to update API key", { variant: "error" });
      },
    });
  };

  return (
    <Dialog
      open={open}
      onClose={onClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 720 } }}
      fullWidth
    >
      <DialogTitle>Edit API Key</DialogTitle>
      <DialogContent>
        <Stack spacing={2.5} mt={1}>
          <TextField
            label="Name"
            fullWidth
            required
            size="small"
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
          <TextField
            label="Owner"
            fullWidth
            size="small"
            value={owner}
            onChange={(e) => setOwner(e.target.value)}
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
                placeholder="Type model name or pattern + Enter (empty = all)"
                helperText={`${PATTERN_HELP} Leave empty to allow all models.`}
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
                placeholder="Type provider name or pattern + Enter (empty = all)"
                helperText={`${PATTERN_HELP} Leave empty to allow all providers.`}
              />
            )}
          />
          {open && keyData?.id && syncedKeyId === keyData.id && (
            <KeyAccessPreview
              keyId={keyData.id}
              allowedModels={allowedModels}
              allowedProviders={allowedProviders}
            />
          )}
          {updateMutation.isError && (
            <Alert severity="error">
              {updateMutation.error?.message || "Failed to update key"}
            </Alert>
          )}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button size="small" onClick={onClose}>
          Cancel
        </Button>
        <Button
          size="small"
          variant="contained"
          onClick={handleSave}
          disabled={!name.trim() || updateMutation.isPending}
        >
          {updateMutation.isPending ? "Saving..." : "Save"}
        </Button>
      </DialogActions>
    </Dialog>
  );
};

EditKeyDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  keyData: PropTypes.object,
};

export default EditKeyDialog;
