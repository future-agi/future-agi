import { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  Typography,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import { useMutation } from "@tanstack/react-query";
import { ClosableDialog } from "src/components/custom-dialog";
import axios, { endpoints } from "src/utils/axios";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { trackPostHogEvent } from "src/utils/PostHog/posthog";
import { expiresAtFromDate } from "../view/keyExpiry";
import { createKeyBody, DEFAULT_KEY_ACCESS } from "../view/keyScopes";
import KeyDetailsFields from "./KeyDetailsFields";
import KeyReveal from "./KeyReveal";
import RuntimePicker from "./RuntimePicker";

const SOURCE = "keys_page";
const NEW_KEY = { name: "", expiry: null, access: DEFAULT_KEY_ACCESS };

// Sent as a message, with the same code as other 400s.
const isDuplicateName = (error) =>
  error?.statusCode === 400 &&
  error.result === "Keys with this already name exists.";

const createdKeys = (response) => {
  const result = response?.data?.result ?? {};
  return {
    apiKey: result.api_key ?? "",
    secretKey: result.secret_key ?? "",
    maskedApiKey: result.masked_api_key ?? "",
    maskedSecretKey: result.masked_secret_key ?? "",
  };
};

// Its state, the one-time keys included, goes when the dialog unmounts it.
function ConnectFlow({ onClose, onCreated, onBusy }) {
  const [runtime, setRuntime] = useState(null);
  const [lastPicked, setLastPicked] = useState(undefined);
  const [details, setDetails] = useState(NEW_KEY);
  const titleRef = useRef(null);

  const name = details.name.trim();
  const expiresAt = expiresAtFromDate(details.expiry);
  // A typed date can be incomplete or past: never read it as "no expiry".
  const expiryInvalid =
    details.expiry !== null &&
    (expiresAt === null || new Date(expiresAt) <= new Date());

  const create = useMutation({
    mutationFn: (body) => axios.post(endpoints.keys.generateSecretKey, body),
    // Don't keep the secret in the mutation cache once the dialog is gone.
    gcTime: 0,
    // Shown in the dialog, next to the button that tries again.
    meta: { errorHandled: true },
    onMutate: () => onBusy(true),
    onSettled: () => onBusy(false),
    onSuccess: () => {
      trackEvent(Events.onboardingApiKeyCreated, { source: SOURCE });
      trackPostHogEvent("api_key_created", { source: SOURCE });
      onCreated();
    },
  });

  // The form is gone once the keys show, so focus moves to the new title.
  useEffect(() => {
    if (create.isSuccess) titleRef.current?.focus();
  }, [create.isSuccess]);

  const nameTaken =
    isDuplicateName(create.error) && create.variables?.key_name === name;
  const createFailed = create.isError && !isDuplicateName(create.error);
  const canCreate = Boolean(name) && !expiryInvalid && !create.isPending;

  const handleSubmit = (event) => {
    event.preventDefault();
    if (!canCreate) return;
    create.mutate({
      ...createKeyBody(name, details.access),
      ...(expiresAt && { expires_at: expiresAt }),
    });
  };

  const handlePick = (id) => {
    setLastPicked(id);
    setRuntime(id);
  };

  const handleBack = () => {
    create.reset();
    setRuntime(null);
  };

  if (!runtime) {
    return (
      <>
        <DialogTitle>Connect to Future AGI</DialogTitle>
        <DialogContent sx={{ pb: 2 }}>
          <Typography
            variant="s1"
            color="text.secondary"
            sx={{ display: "block", mb: 1.5 }}
          >
            Where does your code run?
          </Typography>
          <RuntimePicker onPick={handlePick} lastPicked={lastPicked} />
        </DialogContent>
      </>
    );
  }

  if (create.isSuccess) {
    return (
      <>
        <DialogTitle ref={titleRef} tabIndex={-1} sx={{ outline: "none" }}>
          API key created
        </DialogTitle>
        <DialogContent>
          <KeyReveal
            keys={createdKeys(create.data)}
            showCli={runtime === "machine"}
          />
        </DialogContent>
        <DialogActions>
          <Button variant="contained" color="primary" onClick={onClose}>
            Done
          </Button>
        </DialogActions>
      </>
    );
  }

  return (
    <Box component="form" noValidate onSubmit={handleSubmit}>
      <DialogTitle>Create API key</DialogTitle>
      <DialogContent>
        {runtime === "machine" && (
          <Typography
            variant="s1"
            color="text.secondary"
            sx={{ display: "block", mb: 1.5 }}
          >
            The CLI signs in with an API key.
          </Typography>
        )}
        <KeyDetailsFields
          value={details}
          onChange={(change) => setDetails((prev) => ({ ...prev, ...change }))}
          nameTaken={nameTaken}
          expiryInvalid={expiryInvalid}
          disabled={create.isPending}
        />
        {createFailed && (
          <Alert severity="error" sx={{ mt: 2 }}>
            {typeof create.error?.result === "string"
              ? create.error.result
              : "Couldn't create the key. Try again."}
          </Alert>
        )}
      </DialogContent>
      <DialogActions>
        <Button
          variant="outlined"
          color="inherit"
          onClick={handleBack}
          disabled={create.isPending}
        >
          Back
        </Button>
        <LoadingButton
          type="submit"
          variant="contained"
          color="primary"
          loading={create.isPending}
          disabled={!canCreate}
        >
          Create key
        </LoadingButton>
      </DialogActions>
    </Box>
  );
}

ConnectFlow.propTypes = {
  onClose: PropTypes.func.isRequired,
  onCreated: PropTypes.func.isRequired,
  onBusy: PropTypes.func.isRequired,
};

/** Asks where the code runs, then creates the key that place needs. */
export default function ConnectDialog({ open, onClose, onCreated }) {
  const busy = useRef(false);
  // A key made after the dialog closed could never be shown.
  const handleClose = () => {
    if (!busy.current) onClose();
  };
  return (
    <ClosableDialog open={open} onClose={handleClose} fullWidth maxWidth="sm">
      <ConnectFlow
        onClose={handleClose}
        onCreated={onCreated}
        onBusy={(value) => {
          busy.current = value;
        }}
      />
    </ClosableDialog>
  );
}

ConnectDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  onCreated: PropTypes.func.isRequired,
};
