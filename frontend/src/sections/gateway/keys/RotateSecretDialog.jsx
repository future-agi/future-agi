import React, { useEffect, useId, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  FormControl,
  FormControlLabel,
  FormLabel,
  Radio,
  RadioGroup,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { ClosableDialog } from "src/components/custom-dialog";
import { getGatewayAuthenticationErrorMessage } from "src/utils/errorUtils";
import { replayBlockProps } from "src/utils/replay-block";
import { AUTH_REPLAY_MASK_CLASS } from "src/utils/sessionReplayPolicy";

import EventTime from "../components/EventTime";
import FaIcon from "../providers/ui/FaIcon";
import { copyText } from "../models/copyText";
import { GATEWAY_MONO } from "../utils/fonts";
import { useRotateApiKeySecret } from "./hooks/useApiKeys";
import { keyPrefixLabel, keyReferenceName } from "./key-format";
import {
  DEFAULT_GRACE_PERIOD,
  GRACE_PERIOD_OPTIONS,
  NO_GRACE_WARNING,
  ROTATE_SECRET_MESSAGE,
  previousSecretActive,
} from "./secretRotation";

function errorText(error) {
  const remedy = getGatewayAuthenticationErrorMessage(error);
  if (remedy) return remedy;
  if (typeof error?.result === "string") return error.result;
  if (typeof error?.response?.data?.result === "string")
    return error.response.data.result;
  return error?.message || "";
}

// Rotate secret (TH-14033): pick how long the old secret keeps working, then
// copy the new secret, which this dialog shows once. The secret lives only in
// this dialog's state and is dropped when it closes. While it is shown, only
// Done closes the dialog: a backdrop click, Escape or a close cross would lose
// it, and rotating again to recover ends the secret every app still uses.
export default function RotateSecretDialog({ open, keyData, onClose }) {
  const [grace, setGrace] = useState(DEFAULT_GRACE_PERIOD);
  const [result, setResult] = useState(null);
  const [copied, setCopied] = useState(false);
  const mutation = useRotateApiKeySecret();
  const messageId = `${useId()}-message`;
  const graceLabelId = `${useId()}-grace`;

  useEffect(() => {
    if (!open) {
      setGrace(DEFAULT_GRACE_PERIOD);
      setResult(null);
      setCopied(false);
      mutation.reset();
    }
    // mutation.reset is stable; reset only when the dialog closes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const name = keyData ? keyReferenceName(keyData) : "key";
  const pending = mutation.isPending;
  // A grace period already running ends the moment the key is rotated again:
  // only the secret in use now becomes the previous one.
  const graceRunning = !result && previousSecretActive(keyData);

  const handleClose = () => {
    if (pending) return;
    onClose(result?.key ?? null);
  };

  const handleRotate = () => {
    if (!keyData?.id || pending) return;
    mutation.mutate(
      { keyId: keyData.id, gracePeriod: grace },
      {
        onSuccess: (reply) => {
          if (!reply?.secret) {
            enqueueSnackbar(
              "The secret was rotated, but the new secret was not returned. Rotate it again.",
              { variant: "error" },
            );
            return;
          }
          setResult(reply);
        },
      },
    );
  };

  const handleCopy = async () => {
    if (!result?.secret) return;
    setCopied(await copyText(result.secret, "New secret copied"));
  };

  return (
    <ClosableDialog
      open={open}
      onClose={pending || result ? undefined : handleClose}
      disableEscapeKeyDown={pending || Boolean(result)}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 640 } }}
      fullWidth
      aria-describedby={messageId}
      data-testid="rotate-secret-dialog"
    >
      <DialogTitle sx={{ pr: 7 }}>
        {result ? "Copy the new secret" : `Rotate the secret of ${name}?`}
      </DialogTitle>
      {result ? (
        <DialogContent sx={{ overflowWrap: "anywhere" }}>
          <DialogContentText id={messageId} sx={{ mb: 2 }}>
            Copy this secret now and store it somewhere safe. It will not be
            shown again.
          </DialogContentText>
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 1,
              p: 1.25,
              borderRadius: 1,
              border: "1px solid",
              borderColor: "divider",
              bgcolor: "background.subtle",
            }}
          >
            <Box
              component="code"
              data-testid="rotated-secret"
              {...replayBlockProps(AUTH_REPLAY_MASK_CLASS)}
              sx={{
                fontFamily: GATEWAY_MONO,
                typography: "code_sm",
                flex: 1,
                minWidth: 0,
                wordBreak: "break-all",
              }}
            >
              {result.secret}
            </Box>
            <Button
              size="small"
              variant="outlined"
              startIcon={<FaIcon name="copy" />}
              onClick={handleCopy}
            >
              {copied ? "Copied" : "Copy"}
            </Button>
          </Box>
          <Typography
            typography="s2"
            color="text.secondary"
            sx={{ mt: 2 }}
            data-testid="rotated-previous-until"
          >
            {result.key?.previousSecretActive ? (
              <>
                The previous secret keeps working until{" "}
                <EventTime value={result.key.previousKeyExpiresAt} />. Update
                your apps before then.
              </>
            ) : (
              "The previous secret no longer works."
            )}
          </Typography>
          {result.warning && (
            <Alert severity="warning" sx={{ mt: 2 }}>
              {result.warning}
            </Alert>
          )}
        </DialogContent>
      ) : (
        <DialogContent sx={{ overflowWrap: "anywhere" }}>
          <DialogContentText id={messageId} sx={{ mb: 2 }}>
            {ROTATE_SECRET_MESSAGE}
          </DialogContentText>
          {graceRunning && (
            <Alert
              severity="warning"
              sx={{ mb: 2 }}
              data-testid="rotate-ends-running-grace"
            >
              A grace period is already running: the previous secret{" "}
              <Box component="span" sx={{ fontFamily: GATEWAY_MONO }}>
                {keyPrefixLabel(keyData.previousKeyPrefix)}
              </Box>{" "}
              works until <EventTime value={keyData.previousKeyExpiresAt} />.
              Rotating again ends it immediately. Apps still using it get 401
              errors.
            </Alert>
          )}
          <FormControl>
            <FormLabel id={graceLabelId}>
              Grace period for the old secret
            </FormLabel>
            <RadioGroup
              aria-labelledby={graceLabelId}
              name="grace-period"
              value={grace}
              onChange={(event) => setGrace(event.target.value)}
            >
              {GRACE_PERIOD_OPTIONS.map((option) => (
                <FormControlLabel
                  key={option.value}
                  value={option.value}
                  disabled={pending}
                  control={<Radio size="small" />}
                  label={
                    option.value === DEFAULT_GRACE_PERIOD
                      ? `${option.label} (default)`
                      : option.label
                  }
                />
              ))}
            </RadioGroup>
          </FormControl>
          {grace === "none" && (
            <Alert severity="warning" sx={{ mt: 1 }}>
              {NO_GRACE_WARNING}
            </Alert>
          )}
          {mutation.isError && (
            <Alert severity="error" sx={{ mt: 2 }}>
              The secret was not rotated
              {errorText(mutation.error)
                ? `: ${errorText(mutation.error)}`
                : "."}
            </Alert>
          )}
        </DialogContent>
      )}
      <DialogActions>
        {result ? (
          <Button variant="contained" color="primary" onClick={handleClose}>
            Done
          </Button>
        ) : (
          <>
            <Button variant="outlined" onClick={handleClose} disabled={pending}>
              Cancel
            </Button>
            <Button
              variant="contained"
              color="primary"
              onClick={handleRotate}
              disabled={pending || !keyData?.id}
              aria-busy={pending || undefined}
              startIcon={
                pending ? (
                  <CircularProgress size={14} color="inherit" thickness={5} />
                ) : undefined
              }
            >
              Rotate secret
            </Button>
          </>
        )}
      </DialogActions>
    </ClosableDialog>
  );
}

RotateSecretDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  keyData: PropTypes.object,
  onClose: PropTypes.func.isRequired,
};
