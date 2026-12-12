import React, { useCallback, useEffect, useRef, useState } from "react";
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
import { useQueryClient } from "@tanstack/react-query";
import Iconify from "src/components/iconify";
import { SAML_AUTH_GENERATION_KEY } from "src/auth/saml-bootstrap";
import axios, { endpoints } from "src/utils/axios";
import { SS_KEY_ORG_ID, SS_KEY_WORKSPACE_ID } from "src/utils/sessionKeys";
import { API_KEYS_QUERY_KEY } from "./hooks/useApiKeys";

// The scope a one-time key is issued in: the gateway plus this browser's
// sign-in generation, organization and workspace. The key is shown and copied
// only while that scope is still the current one.
const issuingScope = (gatewayId) =>
  JSON.stringify([
    gatewayId ?? null,
    localStorage.getItem(SAML_AUTH_GENERATION_KEY),
    sessionStorage.getItem(SS_KEY_ORG_ID),
    sessionStorage.getItem(SS_KEY_WORKSPACE_ID),
  ]);

const CreateKeyDialog = ({ open, onClose, gatewayId }) => {
  const currentScope = issuingScope(gatewayId);
  const [step, setStep] = useState("form"); // "form" | "success"
  const [name, setName] = useState("");
  const [owner, setOwner] = useState("");
  const [allowedModels, setAllowedModels] = useState([]);
  const [allowedProviders, setAllowedProviders] = useState([]);
  const [createdKey, setCreatedKey] = useState("");
  const [issuedScope, setIssuedScope] = useState(null);
  const [copied, setCopied] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const queryClient = useQueryClient();
  // Bumped on every reset, so a response or copy that started earlier can
  // tell it no longer belongs to what the dialog shows.
  const revision = useRef(0);
  // True while this dialog waits for its create. A reset stops waiting but
  // never cancels the request, which still settles once the server is done.
  const creating = useRef(false);
  const copyTimer = useRef(null);
  const latest = useRef({ open, gatewayId, onClose });
  latest.current = { open, gatewayId, onClose };

  const resetForm = useCallback(() => {
    revision.current += 1;
    creating.current = false;
    clearTimeout(copyTimer.current);
    setStep("form");
    setName("");
    setOwner("");
    setAllowedModels([]);
    setAllowedProviders([]);
    setCreatedKey("");
    setIssuedScope(null);
    setCopied(false);
    setBusy(false);
    setError("");
  }, []);

  // Opening, closing, or a change of gateway or scope starts from an empty
  // form and stops waiting for a create that is still in flight.
  useEffect(() => {
    resetForm();
  }, [open, currentScope, resetForm]);

  // A sign-in from another tab replaces the sign-in generation: forget any
  // key on screen and close.
  useEffect(() => {
    const onStorage = (event) => {
      if (event.key !== SAML_AUTH_GENERATION_KEY) return;
      resetForm();
      if (latest.current.open) latest.current.onClose();
    };
    window.addEventListener("storage", onStorage);
    return () => {
      window.removeEventListener("storage", onStorage);
      revision.current += 1;
      creating.current = false;
      clearTimeout(copyTimer.current);
    };
  }, [resetForm]);

  const handleClose = () => {
    resetForm();
    onClose();
  };

  const handleCreate = async () => {
    if (creating.current || !name.trim() || !open || !gatewayId) return;
    revision.current += 1;
    const ownRevision = revision.current;
    const ownScope = issuingScope(gatewayId);
    creating.current = true;
    setBusy(true);
    setError("");
    const stillCurrent = () =>
      revision.current === ownRevision &&
      latest.current.open &&
      issuingScope(latest.current.gatewayId) === ownScope;
    try {
      // The issued key lives only in this dialog's state, never in the
      // React Query mutation cache.
      const { data } = await axios.post(endpoints.gateway.createApiKey, {
        gateway_id: gatewayId,
        name,
        owner,
        allowed_models: allowedModels,
        allowed_providers: allowedProviders,
      });
      if (!stillCurrent()) return;
      const key = data?.result?.key;
      if (typeof key !== "string" || !key) {
        throw new Error("Missing issued key");
      }
      setCreatedKey(key);
      setIssuedScope(ownScope);
      setStep("success");
    } catch (failure) {
      if (stillCurrent()) {
        setError(
          (failure?.statusCode ?? failure?.response?.status) === 403
            ? "You do not have permission to create this key."
            : "Unable to create the key. Check the key list before trying again.",
        );
      }
    } finally {
      // Runs once the server has answered, also for a create the dialog
      // stopped waiting for, so the key list includes a key the server
      // stored after Cancel, close or a scope change. Never retry.
      queryClient.invalidateQueries({ queryKey: [API_KEYS_QUERY_KEY] });
      if (revision.current === ownRevision) {
        creating.current = false;
        setBusy(false);
      }
    }
  };

  const handleCopy = async () => {
    if (!createdKey || issuedScope !== issuingScope(latest.current.gatewayId)) {
      handleClose();
      return;
    }
    const ownRevision = revision.current;
    try {
      await navigator.clipboard.writeText(createdKey);
      if (revision.current !== ownRevision) return;
      setCopied(true);
      clearTimeout(copyTimer.current);
      copyTimer.current = setTimeout(() => setCopied(false), 2000);
    } catch {
      if (revision.current === ownRevision) {
        setError("Unable to copy. Allow clipboard access and try again.");
      }
    }
  };

  // Checked during render, so a closed dialog or a new scope never commits
  // the key, even before the reset effect has run.
  if (
    open &&
    step === "success" &&
    createdKey &&
    issuedScope === currentScope
  ) {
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
            <TextField
              fullWidth
              size="small"
              value={createdKey}
              InputProps={{
                readOnly: true,
                sx: { fontFamily: "monospace", fontSize: "0.875rem" },
                endAdornment: (
                  <InputAdornment position="end">
                    <IconButton
                      aria-label="Copy API key"
                      onClick={handleCopy}
                      size="small"
                    >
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
            <Typography variant="body2" color="text.secondary">
              <strong>Name:</strong> {name}
              {owner && (
                <>
                  {" "}
                  &middot; <strong>Owner:</strong> {owner}
                </>
              )}
            </Typography>
            {error && <Alert severity="error">{error}</Alert>}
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
          {error && <Alert severity="error">{error}</Alert>}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={handleClose}>Cancel</Button>
        <Button
          variant="contained"
          onClick={handleCreate}
          disabled={!name.trim() || busy || !gatewayId}
        >
          {busy ? "Creating..." : "Create"}
        </Button>
      </DialogActions>
    </Dialog>
  );
};

CreateKeyDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  gatewayId: PropTypes.string,
};

export default CreateKeyDialog;
