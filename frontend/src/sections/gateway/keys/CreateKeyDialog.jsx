import { getGatewayAuthenticationErrorMessage } from "src/utils/errorUtils";
import React, { useCallback, useLayoutEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import { enqueueSnackbar } from "notistack";

import { usePendingSave } from "../hooks/usePendingSave";
import { GatewayIcon } from "../shell/gateway-icons";
import EventTime from "../components/EventTime";
import GatewayDateTimeField from "../components/GatewayDateTimeField";
import { isoToLocalInput, timeZoneLabel } from "../logs/explorerFilters";
import { useCreateApiKey } from "./hooks/useApiKeys";
import AccessListField from "./AccessListField";
import AllowedIpsField from "./AllowedIpsField";
import AllowedProvidersField from "./AllowedProvidersField";
import MetadataEnforcementField from "./MetadataEnforcementField";
import { LABEL_ABOVE_STYLE } from "./labelAbove";
import { refusedIpsMessage } from "./refusedIps";
import { useKeyAccessOptions } from "./useKeyAccessOptions";
import { smallFieldSx } from "../components/frame/fieldRow";

// Create an API key. The secret comes back once; the page shows it in the
// one-time reveal (onCreated), never here.
const CreateKeyDialog = ({
  open,
  onClose,
  onCreated,
  gatewayId,
  organizationId,
}) => {
  const [name, setName] = useState("");
  const [nameTouched, setNameTouched] = useState(false);
  const [showNameRejection, setShowNameRejection] = useState(false);
  const [metadataEnforcement, setMetadataEnforcement] = useState("off");
  const [allowedModels, setAllowedModels] = useState([]);
  const [allowedProviders, setAllowedProviders] = useState([]);
  const [allowedIps, setAllowedIps] = useState([]);
  const [expiry, setExpiry] = useState("");
  const [expiryIncomplete, setExpiryIncomplete] = useState(false);
  const [expiryFieldKey, setExpiryFieldKey] = useState(0);
  const [createdWithNewerDraft, setCreatedWithNewerDraft] = useState(false);
  const draftVersion = useRef(0);
  // Lock dismissal immediately, before React renders the pending state.
  const createInFlight = useRef(false);
  const createKey = useCreateApiKey();
  const {
    pending: creating,
    timedOut,
    error,
    submitted,
    run,
    reset,
  } = usePendingSave();
  const { modelOptions } = useKeyAccessOptions(gatewayId);

  const resetForm = useCallback(() => {
    reset();
    createInFlight.current = false;
    draftVersion.current = 0;
    setName("");
    setNameTouched(false);
    setShowNameRejection(false);
    setMetadataEnforcement("off");
    setAllowedModels([]);
    setAllowedProviders([]);
    setAllowedIps([]);
    setExpiry("");
    setExpiryIncomplete(false);
    setExpiryFieldKey((n) => n + 1);
    setCreatedWithNewerDraft(false);
  }, [reset]);

  // The parent can close the form or change workspaces or gateways independently
  // of its dismiss buttons. Invalidate that submission before the next draft.
  useLayoutEffect(resetForm, [gatewayId, organizationId, open, resetForm]);

  const handleClose = () => {
    // Wait briefly for the show-once secret. Once the request times out, the
    // user can close the dialog even if it may still succeed on the server.
    if (createInFlight.current) return;
    resetForm();
    onClose();
  };

  const markDraftEdited = () => {
    if (!createInFlight.current) draftVersion.current += 1;
  };

  const changeDraft = (setter, value) => {
    if (createInFlight.current) return false;
    markDraftEdited();
    setter(value);
    return true;
  };

  const expiryDate = expiry ? new Date(expiry) : null;
  const expiryValid =
    !expiryIncomplete &&
    (!expiry ||
      (Number.isFinite(expiryDate.getTime()) &&
        isoToLocalInput(expiryDate.toISOString()) === expiry.slice(0, 16)));
  const expiryError =
    expiryIncomplete || (expiry && !expiryValid)
      ? "Enter a valid expiry or choose Clear expiry."
      : expiryDate && expiryDate.getTime() <= Date.now()
        ? "Choose a future expiry."
        : "";
  const zoneLabel = timeZoneLabel(
    expiryValid && expiryDate ? expiryDate : new Date(),
  );
  const clearExpiry = () => {
    if (createInFlight.current) return;
    markDraftEdited();
    setExpiry("");
    setExpiryIncomplete(false);
    setExpiryFieldKey((n) => n + 1);
  };

  const handleCreate = () => {
    if (createInFlight.current) return;
    const keyName = name.trim();
    if (!keyName) {
      setNameTouched(true);
      return;
    }
    if (expiryError) return;
    setShowNameRejection(false);
    setCreatedWithNewerDraft(false);
    const payload = {
      gateway_id: gatewayId,
      name: keyName,
      metadata_enforcement: metadataEnforcement,
      allowed_models: allowedModels,
      allowed_providers: allowedProviders,
      ...(allowedIps.length ? { allowed_ips: allowedIps } : {}),
      ...(expiryDate ? { expires_at: expiryDate.toISOString() } : {}),
    };
    run(
      { payload, draftVersion: draftVersion.current },
      () => {
        createInFlight.current = true;
        return createKey(payload);
      },
      {
        onError: () => {
          createInFlight.current = false;
          setShowNameRejection(true);
        },
        onSuccess: (result, { snapshot }) => {
          createInFlight.current = false;
          onCreated({
            name: result?.name || payload.name,
            secret: result?.key || "",
            id: result?.id,
            gatewayKeyId: result?.gatewayKeyId ?? result?.gateway_key_id,
            allowedModels:
              result?.allowedModels ??
              result?.allowed_models ??
              payload.allowed_models,
            allowedProviders:
              result?.allowedProviders ??
              result?.allowed_providers ??
              payload.allowed_providers,
            // A legacy reply may normalize omitted lists to []. Retain the
            // submitted restrictions too, rather than widening the example.
            requestedModels: payload.allowed_models,
            requestedProviders: payload.allowed_providers,
          });
          if (draftVersion.current !== snapshot.draftVersion) {
            // The reveal opens above this form. Coming back to it must not
            // erase edits made after a timeout let the user resume typing.
            setCreatedWithNewerDraft(true);
          } else {
            handleClose();
          }
        },
        onStale: ({ ok }) => {
          if (ok) {
            enqueueSnackbar(
              "An earlier request created an API key. Its secret can’t be shown. Rotate the key to get a new secret.",
              { variant: "warning" },
            );
          }
        },
      },
    );
  };

  const nameError = nameTouched && !name.trim();
  const errorCode = error?.response?.data?.code ?? error?.code;
  const errorMessage =
    errorCode === "personal_key_workspace_required"
      ? "Choose or join a workspace to create API keys."
      : getGatewayAuthenticationErrorMessage(error) ||
        error?.message ||
        (typeof error?.result === "string" ? error.result : null) ||
        "Failed to create key";
  const errorStatus = error?.response?.status ?? error?.statusCode;
  // Field validation is serialized as "name: <message>" by the API.
  const rejectedNameMessage =
    errorStatus === 400 && typeof errorMessage === "string"
      ? errorMessage.match(/^name:\s+(.+)$/)?.[1]
      : undefined;
  // A refused address is shown at its field, until the list is edited.
  const ipsRefusal =
    errorStatus === 400 ? refusedIpsMessage(errorMessage) : undefined;
  const ipsError =
    ipsRefusal && submitted?.payload.allowed_ips === allowedIps
      ? ipsRefusal
      : undefined;
  // Report a failed submission without marking a corrected draft invalid.
  const submittedName = submitted?.payload.name;
  const nameFieldError =
    showNameRejection && submittedName === name.trim()
      ? rejectedNameMessage
      : undefined;
  const priorNameRefusal =
    showNameRejection && rejectedNameMessage && submittedName !== name.trim()
      ? `The name "${submittedName}" was refused: ${rejectedNameMessage}`
      : undefined;
  const nameHelp = [
    nameError ? "Enter a name to continue" : nameFieldError,
    priorNameRefusal,
  ]
    .filter(Boolean)
    .join(" ");

  return (
    <ClosableDialog
      open={open}
      onClose={creating ? undefined : handleClose}
      disableEscapeKeyDown={creating}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 720, ...smallFieldSx } }}
      fullWidth
    >
      <DialogTitle>Create API key</DialogTitle>
      {creating && (
        <IconButton
          aria-label="Close"
          size="small"
          onClick={handleClose}
          disabled
          sx={{ position: "absolute", top: 12, right: 12, zIndex: 1 }}
        >
          <GatewayIcon name="close" size={16} />
        </IconButton>
      )}
      <DialogContent>
        <Stack spacing={2} mt={1} onInputCapture={markDraftEdited}>
          <TextField
            label="Name"
            fullWidth
            required
            size="small"
            value={name}
            disabled={creating}
            onChange={(e) => {
              if (changeDraft(setName, e.target.value))
                setShowNameRejection(false);
            }}
            onBlur={() => setNameTouched(true)}
            error={nameError || Boolean(nameFieldError)}
            helperText={nameHelp}
            placeholder="e.g. checkout-service"
            autoFocus
            InputLabelProps={{ style: LABEL_ABOVE_STYLE }}
          />
          <Typography typography="s2" color="text.secondary">
            This personal key belongs to your signed-in account.
          </Typography>
          <MetadataEnforcementField
            value={metadataEnforcement}
            onChange={(next) => changeDraft(setMetadataEnforcement, next)}
            disabled={creating}
          />
          <AccessListField
            label="Allowed models"
            value={allowedModels}
            onChange={(next) => changeDraft(setAllowedModels, next)}
            options={modelOptions}
            disabled={creating}
            emptyMeaning="Leave empty to allow every model. Supports * wildcards and leading - to exclude (excludes win). A provider/model ID and a bare model ID are separate grants."
          />
          <AllowedProvidersField
            gatewayId={gatewayId}
            label="Allowed providers"
            value={allowedProviders}
            onChange={(next) => changeDraft(setAllowedProviders, next)}
            disabled={creating}
          />
          <AllowedIpsField
            value={allowedIps}
            onChange={(next) => changeDraft(setAllowedIps, next)}
            error={ipsError}
            disabled={creating}
          />
          <Stack spacing={0.5}>
            <GatewayDateTimeField
              key={`expiry-${expiryFieldKey}`}
              label="Expiry"
              value={expiry}
              disabled={creating}
              onChange={(next, meta) => {
                if (createInFlight.current) return;
                markDraftEdited();
                setExpiry(next);
                setExpiryIncomplete(Boolean(meta?.invalid));
              }}
              error={Boolean(expiryError)}
              helperText={expiryError || `Optional. Times are in ${zoneLabel}.`}
            />
            <Stack
              direction="row"
              alignItems="center"
              justifyContent="space-between"
              spacing={1}
            >
              <Typography typography="s2" color="text.secondary">
                {expiryError ? null : expiryDate ? (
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
                disabled={creating || (!expiry && !expiryIncomplete)}
                sx={{ flexShrink: 0 }}
              >
                Clear expiry
              </Button>
            </Stack>
          </Stack>
          {timedOut ? (
            <Alert severity="warning">
              The server did not reply, so the key may still be created. Check
              the key list before you try again.
            </Alert>
          ) : error && !rejectedNameMessage && !ipsRefusal ? (
            <Alert severity="error">{errorMessage}</Alert>
          ) : null}
          {createdWithNewerDraft && (
            <Alert severity="info" role="status">
              Key created. Your newer changes were not used.
            </Alert>
          )}
        </Stack>
      </DialogContent>
      <DialogActions
        sx={{ "& .MuiButton-root": { minHeight: { xs: 44, sm: 0 } } }}
      >
        <Button onClick={handleClose} disabled={creating}>
          Cancel
        </Button>
        <Button
          variant="contained"
          color="primary"
          onClick={handleCreate}
          disabled={creating || Boolean(expiryError)}
          aria-live="polite"
        >
          {creating ? "Creating key…" : timedOut ? "Try again" : "Create key"}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
};

CreateKeyDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  onCreated: PropTypes.func.isRequired,
  gatewayId: PropTypes.string,
  organizationId: PropTypes.string,
};

export default CreateKeyDialog;
