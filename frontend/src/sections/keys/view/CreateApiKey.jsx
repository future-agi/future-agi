import {
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Divider,
  IconButton,
  MenuItem,
  TextField,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import { DatePicker } from "@mui/x-date-pickers/DatePicker";
import { startOfDay } from "date-fns";
import Iconify from "src/components/iconify";
import { LoadingButton } from "@mui/lab";
import axios, { endpoints } from "src/utils/axios";
import { useMutation } from "@tanstack/react-query";
import React, { useEffect, useMemo, useRef, useState } from "react";
import { ShowComponent } from "src/components/show";
import { enqueueSnackbar } from "notistack";
import { copyToClipboard } from "src/utils/utils";
import SvgColor from "src/components/svg-color";
import { handleError } from "src/utils/queryErrorHandler";
import { replayBlockProps } from "src/utils/replay-block";
import { useNavigate } from "react-router-dom";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { trackPostHogEvent } from "src/utils/PostHog/posthog";
import { expiresAtFromDate } from "./keyExpiry";
import { createKeyBody, DEFAULT_KEY_ACCESS, KEY_ACCESS } from "./keyScopes";

// KEY_NAME_EXISTS is sent as a message, with the same code as other 400s.
const isDuplicateName = (error) =>
  error?.statusCode === 400 &&
  error.result === "Keys with this already name exists.";

const CreateApiKey = ({
  open,
  onClose,
  refreshGrid,
  onCreated,
  showAccess = true,
  showTracingHandoff = false,
  source = "keys_page",
}) => {
  const navigate = useNavigate();
  const [keyName, setKeyName] = useState("");
  const [expiryDate, setExpiryDate] = useState(null);
  const [access, setAccess] = useState(DEFAULT_KEY_ACCESS);
  const [showKeys, setShowKeys] = useState(false);
  const [revealedFields, setRevealedFields] = useState({
    apiKey: false,
    secretKey: false,
  });
  const [copyFailureMessage, setCopyFailureMessage] = useState("");
  const apiKeyInputRef = useRef(null);
  const secretKeyInputRef = useRef(null);

  const handleClose = () => {
    setKeyName("");
    setExpiryDate(null);
    setAccess(DEFAULT_KEY_ACCESS);
    setShowKeys(false);
    setRevealedFields({ apiKey: false, secretKey: false });
    setCopyFailureMessage("");
    reset();
    onClose();
  };

  // A typed-in date can be incomplete or in the past; the picker only blocks
  // past dates in its calendar. Never fall back to "no expiry" for it.
  const expiresAt = expiresAtFromDate(expiryDate);
  const isExpiryInvalid =
    expiryDate !== null &&
    (expiresAt === null || new Date(expiresAt) <= new Date());

  const {
    mutate: handleAddApiKey,
    data: createdKey,
    isPending: loading,
    variables: submittedName,
    error,
    reset,
  } = useMutation({
    mutationFn: (name) =>
      axios.post(endpoints.keys.generateSecretKey, {
        ...createKeyBody(name, access),
        ...(expiresAt && { expires_at: expiresAt }),
      }),
    meta: { errorHandled: true },
    onError: (err) => {
      if (!isDuplicateName(err)) handleError(err);
    },
    onSuccess: (response) => {
      setShowKeys(true);
      trackEvent(Events.onboardingApiKeyCreated, { source });
      trackPostHogEvent("api_key_created", { source });
      const result = response?.data?.result || {};
      const apiKey = result.api_key || result.apiKey || "";
      const secretKey = result.secret_key || result.secretKey || "";
      if (apiKey && secretKey) {
        onCreated?.({
          apiKey,
          secretKey,
          maskedApiKey: result.masked_api_key || result.maskedApiKey || "",
          maskedSecretKey:
            result.masked_secret_key || result.maskedSecretKey || "",
        });
      }
      refreshGrid?.();
    },
  });

  useEffect(() => {
    if (!open) {
      setKeyName("");
      setExpiryDate(null);
      setAccess(DEFAULT_KEY_ACCESS);
      setShowKeys(false);
      setRevealedFields({ apiKey: false, secretKey: false });
      setCopyFailureMessage("");
      reset();
    }
  }, [open, reset]);

  const nameTaken = submittedName === keyName && isDuplicateName(error);

  const isSecretKey = useMemo(() => {
    return createdKey && showKeys && open;
  }, [showKeys, createdKey, open]);

  const keyResult = createdKey?.data?.result || {};
  const keys = {
    apiKey: keyResult.api_key || keyResult.apiKey || "",
    secretKey: keyResult.secret_key || keyResult.secretKey || "",
    maskedApiKey: keyResult.masked_api_key || keyResult.maskedApiKey || "",
    maskedSecretKey:
      keyResult.masked_secret_key || keyResult.maskedSecretKey || "",
  };

  const envSnippet = `FI_API_KEY="${keys.apiKey || ""}"\nFI_SECRET_KEY="${keys.secretKey || ""}"`;

  const selectFieldValue = (inputRef) => {
    const selectNow = () => {
      const input = inputRef?.current;
      if (!input || input.disabled) return;
      input.focus?.({ preventScroll: true });
      input.select?.();
    };
    if (typeof window !== "undefined" && window.requestAnimationFrame) {
      window.requestAnimationFrame(selectNow);
    } else {
      selectNow();
    }
  };

  const handleCopyValue = async (
    text,
    { successMessage = "Copied to clipboard", field, inputRef } = {},
  ) => {
    const copied = await copyToClipboard(text);
    if (copied) {
      setCopyFailureMessage("");
      enqueueSnackbar(successMessage, { variant: "success" });
      return;
    }
    if (field) {
      setRevealedFields((prev) => ({ ...prev, [field]: true }));
      selectFieldValue(inputRef);
    }
    const fallbackMessage =
      "Could not copy automatically. Select the value below and press Ctrl+C (Cmd+C on Mac).";
    setCopyFailureMessage(fallbackMessage);
    enqueueSnackbar(fallbackMessage, { variant: "error" });
  };

  return (
    <Dialog
      open={open}
      onClose={handleClose}
      aria-labelledby="api-key-dialog"
      data-show-access={showAccess ? "true" : "false"}
      fullWidth
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 720 } }}
    >
      <Box sx={{ padding: 2 }}>
        <DialogTitle
          id="api-key-dialog"
          sx={{
            gap: 1,
            display: "flex",
            flexDirection: "column",
            padding: 0,
            margin: 0,
          }}
        >
          <Box
            display="flex"
            alignItems="center"
            justifyContent="space-between"
          >
            <Typography color="text.primary" fontWeight={600} fontSize="14px">
              {isSecretKey ? "Key’s Generated" : "Key Name"}
            </Typography>
            <IconButton onClick={handleClose}>
              <Iconify icon="solar:close-linear" />
            </IconButton>
          </Box>
        </DialogTitle>

        <DialogContent sx={{ padding: 0, margin: 0 }}>
          <ShowComponent condition={!isSecretKey}>
            <Box sx={{ marginTop: 2 }}>
              <TextField
                label={"Key name"}
                value={keyName}
                error={nameTaken}
                helperText={
                  nameTaken &&
                  "A key with this name already exists. Choose another name."
                }
                FormHelperTextProps={{ role: "alert" }}
                onChange={(e) => setKeyName(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    if (!isExpiryInvalid) handleAddApiKey(keyName);
                  }
                }}
                fullWidth
                placeholder="Enter your key name"
                variant="outlined"
                required
                size="small"
              />
              <DatePicker
                label="Expires on (optional)"
                value={expiryDate}
                onChange={setExpiryDate}
                minDate={startOfDay(new Date())}
                disablePast
                slotProps={{
                  field: { clearable: true },
                  textField: {
                    size: "small",
                    fullWidth: true,
                    helperText:
                      "Valid through the end of this day. Leave empty for a key that never expires.",
                  },
                }}
                sx={{ marginTop: 2 }}
              />
              {/* A key made for a code snippet sends data, so only the Keys
                  pages offer a narrower one. */}
              {showAccess && (
                <TextField
                  select
                  label="Access"
                  value={access}
                  onChange={(e) => setAccess(e.target.value)}
                  helperText={
                    KEY_ACCESS.find(({ value }) => value === access)?.help ||
                    "Acts as you, with everything you can do."
                  }
                  fullWidth
                  size="small"
                  sx={{ marginTop: 2 }}
                >
                  {KEY_ACCESS.map(({ value, label }) => (
                    <MenuItem key={value} value={value}>
                      {label}
                    </MenuItem>
                  ))}
                </TextField>
              )}
            </Box>
          </ShowComponent>
          <ShowComponent condition={isSecretKey}>
            <Box
              {...replayBlockProps()}
              sx={{
                marginTop: 2,
                display: "flex",
                flexDirection: "column",
                gap: 2,
              }}
            >
              <Typography variant="body2">
                Copy the API key and secret key before closing this dialog.
                Store both securely. You can only copy them here.
              </Typography>
              {copyFailureMessage && (
                <Typography role="alert" variant="body2" color="error.main">
                  {copyFailureMessage}
                </Typography>
              )}
              <Box display="flex" gap={1}>
                <TextField
                  label={"API key"}
                  value={
                    revealedFields.apiKey ? keys.apiKey : keys?.maskedApiKey
                  }
                  inputRef={apiKeyInputRef}
                  fullWidth
                  disabled={!revealedFields.apiKey}
                  InputProps={
                    revealedFields.apiKey ? { readOnly: true } : undefined
                  }
                  variant="outlined"
                  size="small"
                />
                <IconButton
                  aria-label={
                    revealedFields.apiKey ? "Hide API key" : "Show API key"
                  }
                  onClick={() =>
                    setRevealedFields((prev) => ({
                      ...prev,
                      apiKey: !prev.apiKey,
                    }))
                  }
                  sx={{
                    border: "1px solid",
                    borderColor: "divider",
                    px: 1.5,
                  }}
                >
                  <Iconify
                    icon={
                      revealedFields.apiKey
                        ? "solar:eye-closed-linear"
                        : "solar:eye-linear"
                    }
                    width={18}
                  />
                </IconButton>
                <IconButton
                  aria-label="Copy API key"
                  onClick={() =>
                    handleCopyValue(keys.apiKey, {
                      field: "apiKey",
                      inputRef: apiKeyInputRef,
                    })
                  }
                  sx={{
                    border: "1px solid",
                    borderColor: "divider",
                    px: 2,
                  }}
                >
                  <SvgColor
                    src="/assets/icons/ic_copy.svg"
                    alt="Copy"
                    sx={{
                      width: "18px",
                      height: "18px",
                      color: "text.disabled",
                    }}
                  />
                </IconButton>
              </Box>
              <Box display="flex" gap={1}>
                <TextField
                  label={"Secret key"}
                  value={
                    revealedFields.secretKey
                      ? keys.secretKey
                      : keys.maskedSecretKey
                  }
                  inputRef={secretKeyInputRef}
                  fullWidth
                  disabled={!revealedFields.secretKey}
                  InputProps={
                    revealedFields.secretKey ? { readOnly: true } : undefined
                  }
                  variant="outlined"
                  size="small"
                />
                <IconButton
                  aria-label={
                    revealedFields.secretKey
                      ? "Hide secret key"
                      : "Show secret key"
                  }
                  onClick={() =>
                    setRevealedFields((prev) => ({
                      ...prev,
                      secretKey: !prev.secretKey,
                    }))
                  }
                  sx={{
                    border: "1px solid",
                    borderColor: "divider",
                    px: 1.5,
                  }}
                >
                  <Iconify
                    icon={
                      revealedFields.secretKey
                        ? "solar:eye-closed-linear"
                        : "solar:eye-linear"
                    }
                    width={18}
                  />
                </IconButton>
                <IconButton
                  aria-label="Copy secret key"
                  onClick={() =>
                    handleCopyValue(keys.secretKey, {
                      field: "secretKey",
                      inputRef: secretKeyInputRef,
                    })
                  }
                  sx={{
                    border: "1px solid",
                    borderColor: "divider",
                    px: 2,
                  }}
                >
                  <SvgColor
                    src="/assets/icons/ic_copy.svg"
                    alt="Copy"
                    sx={{
                      width: "18px",
                      height: "18px",
                      color: "text.disabled",
                    }}
                  />
                </IconButton>
              </Box>
              {showTracingHandoff && (
                <>
                  <Divider orientation="horizontal" />
                  <Box
                    sx={{
                      display: "flex",
                      flexDirection: "column",
                      gap: 1,
                    }}
                  >
                    <Typography variant="subtitle2" color="text.primary">
                      Next: send your first trace
                    </Typography>
                    <Typography variant="body2" color="text.secondary">
                      Add these environment variables to your app, then follow
                      the tracing setup guide.
                    </Typography>
                    <Box
                      sx={{
                        p: 1.5,
                        borderRadius: 1,
                        bgcolor: "background.neutral",
                        border: "1px solid",
                        borderColor: "divider",
                        display: "flex",
                        alignItems: "flex-start",
                        justifyContent: "space-between",
                        gap: 1,
                      }}
                    >
                      <Box
                        component="pre"
                        data-testid="api-key-env-snippet"
                        sx={{
                          m: 0,
                          fontFamily: "monospace",
                          fontSize: "0.75rem",
                          overflowX: "auto",
                          whiteSpace: "pre-wrap",
                          wordBreak: "break-all",
                        }}
                      >
                        {envSnippet}
                      </Box>
                      <Button
                        size="small"
                        variant="outlined"
                        sx={{ flexShrink: 0 }}
                        onClick={() =>
                          handleCopyValue(envSnippet, {
                            successMessage: "Snippet copied to clipboard",
                          })
                        }
                      >
                        Copy
                      </Button>
                    </Box>
                  </Box>
                </>
              )}
            </Box>
          </ShowComponent>
        </DialogContent>
        <ShowComponent condition={!isSecretKey}>
          <DialogActions sx={{ padding: 0, marginTop: 4 }}>
            <Button variant="outlined" onClick={handleClose} size="small">
              Cancel
            </Button>
            <LoadingButton
              type="button"
              size="small"
              variant="contained"
              color="primary"
              onClick={() => handleAddApiKey(keyName)}
              loading={loading}
              disabled={!keyName || isExpiryInvalid}
            >
              Next
            </LoadingButton>
          </DialogActions>
        </ShowComponent>
        <ShowComponent condition={isSecretKey}>
          <DialogActions sx={{ padding: 0, marginTop: 4 }}>
            {showTracingHandoff ? (
              <>
                <Button
                  variant="outlined"
                  fullWidth
                  onClick={handleClose}
                  size="small"
                >
                  Done
                </Button>
                <Button
                  type="button"
                  size="small"
                  fullWidth
                  variant="contained"
                  color="primary"
                  onClick={() => {
                    trackEvent(Events.onboardingNextStepClicked, {
                      action: "setup_tracing",
                    });
                    handleClose();
                    navigate(
                      "/dashboard/get-started?tab=SetupObsabilityInApplication",
                    );
                  }}
                >
                  Set up tracing
                </Button>
              </>
            ) : (
              <Button
                variant="contained"
                color="primary"
                fullWidth
                onClick={handleClose}
                size="small"
              >
                Done
              </Button>
            )}
          </DialogActions>
        </ShowComponent>
      </Box>
    </Dialog>
  );
};

export default CreateApiKey;

CreateApiKey.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  refreshGrid: PropTypes.func,
  onCreated: PropTypes.func,
  showAccess: PropTypes.bool,
  showTracingHandoff: PropTypes.bool,
  source: PropTypes.oneOf(["get_started", "keys_page", "observe_step"]),
};
