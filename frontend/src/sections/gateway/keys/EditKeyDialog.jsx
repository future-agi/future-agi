import { getInlineActionErrorMessage } from "src/utils/errorUtils";
import React, { useState, useLayoutEffect, useRef } from "react";
import PropTypes from "prop-types";
import {
  DialogTitle,
  DialogContent,
  DialogActions,
  Button,
  TextField,
  Stack,
  Typography,
  Alert,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import { enqueueSnackbar } from "notistack";

import { useUpdateApiKey } from "./hooks/useApiKeys";
import AccessListField from "./AccessListField";
import AllowedIpsField from "./AllowedIpsField";
import AllowedProvidersField from "./AllowedProvidersField";
import MetadataEnforcementField from "./MetadataEnforcementField";
import { LABEL_ABOVE_STYLE } from "./labelAbove";
import { refusedIpsMessage } from "./refusedIps";
import { useKeyAccessOptions } from "./useKeyAccessOptions";
import {
  PENDING_SAVE_TIMEOUT_MESSAGE,
  usePendingSave,
} from "../hooks/usePendingSave";
import EventTime from "../components/EventTime";
import GatewayDateTimeField from "../components/GatewayDateTimeField";
import { isoToLocalInput, timeZoneLabel } from "../logs/explorerFilters";
import { GATEWAY_MONO } from "../utils/fonts";
import { keyDisplayName, keyPrefixLabel } from "./key-format";
import { smallFieldSx } from "../components/frame/fieldRow";

// Every field in the dialog stands 28 px high, the same as the expiry's date
// and time field: single-line inputs at 28, the access lists at least 28
// (their chips wrap onto more lines).
const EditKeyDialog = ({ open, onClose, keyData, gatewayId }) => {
  const [name, setName] = useState("");
  const [owner, setOwner] = useState("");
  const [metadataEnforcement, setMetadataEnforcement] = useState("off");
  const [allowedModels, setAllowedModels] = useState([]);
  const [allowedProviders, setAllowedProviders] = useState([]);
  const [allowedIps, setAllowedIps] = useState([]);
  // Sent only when edited here: a limit set elsewhere since is not undone.
  const [allowedIpsChanged, setAllowedIpsChanged] = useState(false);
  const [nameTouched, setNameTouched] = useState(false);
  const [expiry, setExpiry] = useState("");
  const [expiryChanged, setExpiryChanged] = useState(false);
  const [expiryCleared, setExpiryCleared] = useState(false);
  // Typed text that is not a whole date and time yet (the field reports "").
  const [expiryIncomplete, setExpiryIncomplete] = useState(false);
  // Remounts the date field when the expiry is set from outside it (the
  // dialog opening, Clear expiry), so no half-typed text stays behind.
  const [expiryFieldKey, setExpiryFieldKey] = useState(0);
  const [savedWithNewerDraft, setSavedWithNewerDraft] = useState(false);
  const draftVersion = useRef(0);
  const markDraftEdited = () => {
    draftVersion.current += 1;
  };
  const changeDraft = (setter, value) => {
    markDraftEdited();
    setter(value);
  };
  // The date field reports a wall-clock time with no zone: it is the
  // viewer's local time, the zone the note names and the "Expires" line
  // shows. A local time a daylight-saving change skips does not read back
  // the same, so it is refused rather than moved.
  const expiryDate = expiry ? new Date(expiry) : null;
  const expiryValid =
    !expiryIncomplete &&
    (!expiry ||
      (Number.isFinite(expiryDate.getTime()) &&
        isoToLocalInput(expiryDate.toISOString()) === expiry.slice(0, 16)));
  const expiryError =
    expiryChanged && !expiryCleared
      ? !expiry || !expiryValid
        ? "Enter a valid expiry or choose Clear expiry."
        : expiryDate.getTime() <= Date.now()
          ? "Choose a future expiry."
          : ""
      : "";
  const zoneLabel = timeZoneLabel(
    expiryValid && expiryDate ? expiryDate : new Date(),
  );
  const clearExpiry = () => {
    markDraftEdited();
    setExpiry("");
    setExpiryIncomplete(false);
    setExpiryChanged(true);
    setExpiryCleared(true);
    setExpiryFieldKey((n) => n + 1);
  };

  // A key the gateway synced without a name can be saved without one; a key
  // that has a name cannot lose it here.
  const arrivedUnnamed = !String(keyData?.name ?? "").trim();
  const nameMissing = !arrivedUnnamed && !name.trim();
  const prefix = keyData?.keyPrefix ? keyPrefixLabel(keyData.keyPrefix) : "";

  const { mutateAsync: updateKey, reset: resetUpdate } = useUpdateApiKey();
  const {
    pending: saving,
    timedOut,
    error,
    submitted,
    run,
    reset,
  } = usePendingSave();
  const { modelOptions } = useKeyAccessOptions(gatewayId);

  // Fill the form and clear an earlier failure when the dialog opens (or is
  // pointed at another key), not when the same key is refetched while open:
  // that would wipe a live error and the user's edits.
  const keyId = keyData?.id;
  const keyDataRef = useRef(keyData);
  keyDataRef.current = keyData;
  useLayoutEffect(() => {
    reset();
    draftVersion.current = 0;
    setSavedWithNewerDraft(false);
    const keyData = keyDataRef.current;
    if (keyData && open) {
      resetUpdate?.();
      setNameTouched(false);
      setName(keyData.name || "");
      setOwner(keyData.owner || "");
      setMetadataEnforcement(keyData.metadataEnforcement || "off");
      setAllowedModels(keyData.allowedModels || []);
      setAllowedProviders(keyData.allowedProviders || []);
      setAllowedIps(keyData.allowedIps || []);
      setAllowedIpsChanged(false);
      const stored = keyData.expiresAt ?? keyData.expires_at;
      setExpiry(stored ? isoToLocalInput(stored) : "");
      setExpiryIncomplete(false);
      setExpiryChanged(false);
      setExpiryCleared(false);
      setExpiryFieldKey((n) => n + 1);
    }
  }, [gatewayId, keyId, open, reset, resetUpdate]);

  const handleClose = () => {
    reset();
    resetUpdate?.();
    onClose();
  };

  const handleSave = () => {
    if (nameMissing) {
      setNameTouched(true);
      return;
    }
    if (!keyId || expiryError) return;
    setSavedWithNewerDraft(false);
    const payload = {
      keyId,
      // A key that came without a name may stay unnamed: its other changes
      // save, and the name is left as it is.
      ...(name.trim() ? { name: name.trim() } : {}),
      owner: owner.trim(),
      metadata_enforcement: metadataEnforcement,
      allowed_models: allowedModels,
      allowed_providers: allowedProviders,
      ...(allowedIpsChanged ? { allowed_ips: allowedIps } : {}),
      ...(expiryChanged
        ? { expires_at: expiryDate ? expiryDate.toISOString() : null }
        : {}),
    };
    run(
      { payload, draftVersion: draftVersion.current },
      () => updateKey(payload),
      {
        onSuccess: (_, { snapshot }) => {
          if (draftVersion.current !== snapshot.draftVersion) {
            setSavedWithNewerDraft(true);
            return;
          }
          enqueueSnackbar("API key updated", { variant: "success" });
          handleClose();
        },
      },
    );
  };

  // A refusal the workspace recovery handles shows one calm line.
  const updateErrorMessage = timedOut
    ? PENDING_SAVE_TIMEOUT_MESSAGE
    : error
      ? getInlineActionErrorMessage(error, "Failed to update key")
      : null;
  // A refused address is shown at its field, until the list is edited.
  const ipsRefusal = refusedIpsMessage(updateErrorMessage);
  const ipsError =
    ipsRefusal && submitted?.payload.allowed_ips === allowedIps
      ? ipsRefusal
      : undefined;

  return (
    <ClosableDialog
      open={open}
      onClose={handleClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 720, ...smallFieldSx } }}
      fullWidth
    >
      <DialogTitle>
        Edit {keyData ? keyDisplayName(keyData) : "API key"}
        {prefix && (
          <>
            {" "}
            <Typography
              component="span"
              typography="s2"
              color="text.secondary"
              sx={{ display: "block", fontFamily: GATEWAY_MONO }}
            >
              {prefix}
            </Typography>
          </>
        )}
      </DialogTitle>
      <DialogContent>
        <Stack spacing={2} mt={1} onInputCapture={markDraftEdited}>
          <TextField
            label="Name"
            fullWidth
            required={!arrivedUnnamed}
            size="small"
            value={name}
            onChange={(e) => changeDraft(setName, e.target.value)}
            onBlur={() => setNameTouched(true)}
            error={nameTouched && nameMissing}
            helperText={
              nameTouched && nameMissing
                ? "A key with a name cannot go back to Unnamed key. Enter a name."
                : arrivedUnnamed
                  ? "Optional. Leave empty to keep it as Unnamed key."
                  : undefined
            }
            InputLabelProps={{ style: LABEL_ABOVE_STYLE }}
          />
          <TextField
            label="Owner"
            fullWidth
            size="small"
            value={owner}
            onChange={(e) => changeDraft(setOwner, e.target.value)}
            InputLabelProps={{ style: LABEL_ABOVE_STYLE }}
          />
          <MetadataEnforcementField
            value={metadataEnforcement}
            onChange={(next) => changeDraft(setMetadataEnforcement, next)}
          />
          <AccessListField
            label="Allowed models"
            value={allowedModels}
            onChange={(next) => changeDraft(setAllowedModels, next)}
            options={modelOptions}
            emptyMeaning="Leave empty to allow every model. Supports * wildcards and leading - to exclude (excludes win). A provider/model ID and a bare model ID are separate grants."
          />
          <AllowedProvidersField
            gatewayId={gatewayId}
            label="Allowed providers"
            value={allowedProviders}
            onChange={(next) => changeDraft(setAllowedProviders, next)}
          />
          <AllowedIpsField
            value={allowedIps}
            onChange={(next) => {
              changeDraft(setAllowedIps, next);
              setAllowedIpsChanged(true);
            }}
            error={ipsError}
            // The answer to this save is shown here, for the list it sent.
            disabled={saving}
          />
          <Stack spacing={0.5}>
            <GatewayDateTimeField
              key={`expiry-${keyId}-${expiryFieldKey}`}
              label="Expiry"
              value={expiry}
              onChange={(next, meta) => {
                markDraftEdited();
                setExpiry(next);
                setExpiryIncomplete(Boolean(meta?.invalid));
                setExpiryChanged(true);
                setExpiryCleared(false);
              }}
              error={Boolean(expiryError)}
              helperText={expiryError || `Times are in ${zoneLabel}.`}
            />
            <Stack
              direction="row"
              alignItems="center"
              justifyContent="space-between"
              spacing={1}
            >
              <Typography typography="s2" color="text.secondary">
                {expiryError ? null : expiry ? (
                  <>
                    Expires <EventTime value={expiryDate} />
                  </>
                ) : (
                  "No expiry."
                )}
              </Typography>
              <Button
                size="small"
                variant="outlined"
                onClick={clearExpiry}
                disabled={!expiry && (!expiryChanged || expiryCleared)}
                sx={{ flexShrink: 0 }}
              >
                Clear expiry
              </Button>
            </Stack>
            {expiryChanged && !expiryError && (
              <Typography typography="s2" color="text.secondary">
                The gateway applies a changed expiry within about a minute.
              </Typography>
            )}
          </Stack>
          {updateErrorMessage && !ipsRefusal && (
            <Alert severity={timedOut ? "warning" : "error"}>
              {updateErrorMessage}
            </Alert>
          )}
          {savedWithNewerDraft && (
            <Alert severity="info" role="status">
              Saved. Your newer changes are not saved yet.
            </Alert>
          )}
        </Stack>
      </DialogContent>
      <DialogActions
        sx={{ "& .MuiButton-root": { minHeight: { xs: 44, sm: 0 } } }}
      >
        <Button onClick={handleClose}>Cancel</Button>
        <Button
          variant="contained"
          color="primary"
          onClick={handleSave}
          disabled={saving || Boolean(expiryError)}
          aria-live="polite"
        >
          {saving ? "Saving…" : timedOut ? "Try again" : "Save changes"}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
};

EditKeyDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  keyData: PropTypes.object,
  gatewayId: PropTypes.string,
};

export default EditKeyDialog;
