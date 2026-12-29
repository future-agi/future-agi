import React, { useState } from "react";
import { useSnackbar } from "notistack";
import {
  Box,
  Button,
  Checkbox,
  FormControlLabel,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useEditAgentConnection } from "src/api/agents/agentDetail";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import {
  isEndpointKeyReentryError,
  isSameEndpointOrigin,
  isValidEndpointUrl,
} from "./agentConnections";
import { MONO } from "./format";

export interface EndpointReachEditorProps {
  agentId: string;
  currentUrl?: string | null;
  hasStoredKey: boolean;
  onSaved: () => void;
  onCancel: () => void;
}

type ValidationError = {
  field: "url" | "apiKey";
  message: string;
};

/**
 * Inline endpoint URL editor on the Connections tab.
 *
 * The backend preserves a stored API key across path-only edits on the same
 * origin, but refuses to carry a stored key to a different scheme, host, or
 * port unless the key is re-entered (or explicitly cleared with an empty
 * `api_key`).
 */
export default function EndpointReachEditor({
  agentId,
  currentUrl,
  hasStoredKey,
  onSaved,
  onCancel,
}: EndpointReachEditorProps) {
  const { enqueueSnackbar } = useSnackbar();
  const editConnection = useEditAgentConnection(agentId);

  const [draft, setDraft] = useState({
    url: currentUrl || "",
    apiKey: "",
    clearKey: false,
  });
  const [serverRequestedKey, setServerRequestedKey] = useState(false);
  const [validationError, setValidationError] =
    useState<ValidationError | null>(null);

  const trimmedUrl = draft.url.trim();
  const validDraftUrl = isValidEndpointUrl(trimmedUrl);
  const urlChangedOrigin =
    validDraftUrl && !isSameEndpointOrigin(currentUrl, trimmedUrl);
  const needsKeyReentry =
    urlChangedOrigin && (hasStoredKey || serverRequestedKey);

  const serverError = editConnection.error
    ? errorMessage(editConnection.error) || "Couldn't save the endpoint URL."
    : null;
  const serverNeedsKey =
    Boolean(editConnection.error) &&
    isEndpointKeyReentryError(editConnection.error);

  const urlErrorMessage =
    validationError?.field === "url" ? validationError.message : null;
  const keyErrorMessage =
    validationError?.field === "apiKey" ? validationError.message : null;
  const bannerError = urlErrorMessage ?? serverError;

  const clearErrors = () => {
    setValidationError(null);
    if (editConnection.error) {
      editConnection.reset();
    }
  };

  const handleSubmit = (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (editConnection.isPending) return;

    if (!validDraftUrl) {
      setValidationError({
        field: "url",
        message: "Enter a valid http:// or https:// endpoint URL.",
      });
      return;
    }

    const trimmedKey = draft.apiKey.trim();
    if (needsKeyReentry && !draft.clearKey && !trimmedKey) {
      setValidationError({
        field: "apiKey",
        message:
          'Enter the API key for this endpoint, or select "Continue without an API key".',
      });
      return;
    }

    setValidationError(null);
    const payload: { websocket_url: string; api_key?: string } = {
      websocket_url: trimmedUrl,
    };
    if (needsKeyReentry) {
      payload.api_key = draft.clearKey ? "" : trimmedKey;
    }

    editConnection.mutate(payload, {
      onSuccess: () => {
        const message = !needsKeyReentry
          ? "Endpoint URL saved."
          : draft.clearKey
            ? "Endpoint URL saved without an API key."
            : "Endpoint URL and API key saved.";
        enqueueSnackbar(message, { variant: "success" });
        onSaved();
      },
      onError: (err) => {
        if (isEndpointKeyReentryError(err)) {
          setServerRequestedKey(true);
        }
      },
    });
  };

  return (
    <Box
      component="form"
      onSubmit={handleSubmit}
      noValidate
      sx={{ width: "100%" }}
    >
      <Stack spacing={1.25}>
        <Stack
          direction={{ xs: "column", sm: "row" }}
          spacing={1}
          alignItems={{ sm: "center" }}
        >
          <TextField
            size="small"
            fullWidth
            placeholder="https://agent.example.com/chat"
            value={draft.url}
            onChange={(e) => {
              setDraft((prev) => ({ ...prev, url: e.target.value }));
              clearErrors();
            }}
            error={Boolean(urlErrorMessage || (serverError && !serverNeedsKey))}
            disabled={editConnection.isPending}
            inputProps={{
              "aria-label": "Endpoint URL",
              "data-testid": "connections-endpoint-input",
              style: { fontFamily: MONO },
            }}
          />
          <Stack direction="row" spacing={1} sx={{ flexShrink: 0 }}>
            <Button
              type="submit"
              size="small"
              variant="contained"
              color="primary"
              disabled={editConnection.isPending || !trimmedUrl}
              data-testid="connections-endpoint-save"
            >
              Save
            </Button>
            <Button
              type="button"
              size="small"
              color="inherit"
              disabled={editConnection.isPending}
              onClick={onCancel}
            >
              Cancel
            </Button>
          </Stack>
        </Stack>

        {needsKeyReentry && (
          <Stack spacing={0.5} data-testid="connections-endpoint-key-section">
            <TextField
              size="small"
              fullWidth
              label="API key"
              type="password"
              autoComplete="new-password"
              placeholder="Enter API key for the new endpoint"
              value={draft.apiKey}
              onChange={(e) => {
                setDraft((prev) => ({ ...prev, apiKey: e.target.value }));
                clearErrors();
              }}
              error={Boolean(keyErrorMessage || serverNeedsKey)}
              helperText={
                keyErrorMessage ||
                "Stored API keys aren't carried to a different host, scheme, or port. Re-enter the key to keep authenticating requests."
              }
              disabled={editConnection.isPending || draft.clearKey}
              inputProps={{
                "aria-label": "API key",
                "data-testid": "connections-endpoint-api-key-input",
                style: { fontFamily: MONO },
              }}
            />
            <FormControlLabel
              sx={{ ml: -0.5 }}
              control={
                <Checkbox
                  size="small"
                  checked={draft.clearKey}
                  disabled={editConnection.isPending}
                  onChange={(e) => {
                    setDraft((prev) => ({
                      ...prev,
                      clearKey: e.target.checked,
                    }));
                    clearErrors();
                  }}
                  inputProps={
                    {
                      "data-testid": "connections-endpoint-clear-key",
                    } as React.InputHTMLAttributes<HTMLInputElement>
                  }
                />
              }
              label={
                <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                  Continue without an API key
                </Typography>
              }
            />
          </Stack>
        )}

        {bannerError && (
          <Typography
            role="alert"
            data-testid="connections-endpoint-error"
            sx={{ typography: "s3", color: "status.danger.fg" }}
          >
            {bannerError}
          </Typography>
        )}
      </Stack>
    </Box>
  );
}
